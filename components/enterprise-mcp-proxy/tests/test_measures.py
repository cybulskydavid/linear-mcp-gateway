"""Which proposals a reporting window counts, and how long their decisions took."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from proxy.core import measures
from proxy.core.audit import OperationEvents
from proxy.core.decisions import ApprovalDecision
from proxy.core.measures import DecisionSummary
from proxy.identity.persons import CallerIdentity
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import database_engine
from proxy.settings import ProxySettings
from support import postgres
from support.gateway_helpers import (
    OPERATOR_ID,
    add_event,
    call_tool,
    change_state,
    decide,
    for_source,
    gateway_service,
    gateway_settings,
    gateway_store,
    operator_approve,
    proposal_payload,
    propose,
    service_of,
    sign_in,
)

MIDNIGHT = datetime(2026, 12, 1, tzinfo=UTC)
CREATION = OperationEvents("create_linear_issue")


def _backdate_last_event(settings: ProxySettings, at: datetime) -> None:
    """Moves the last event to `at`, which nothing can do without lifting the audit trail's guard:
    as the owner, with the trigger disabled for this one statement."""
    engine = database_engine(postgres.owner_url(settings.database_url.get_secret_value()))
    try:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE run_events DISABLE TRIGGER run_events_append_only")
            )
            connection.execute(
                text(
                    "UPDATE run_events SET created_at = :at "
                    "WHERE id = (SELECT MAX(id) FROM run_events)"
                ),
                {"at": at},
            )
            connection.execute(
                text("ALTER TABLE run_events ENABLE ALWAYS TRIGGER run_events_append_only")
            )
    finally:
        engine.dispose()


class Trail:
    """An audit trail with chosen times, written as the gateway has always written it. Used as a
    context manager, it closes its store on the way out."""

    def __init__(self, tmp_path: Path) -> None:
        self._settings = gateway_settings(tmp_path)
        self._store = gateway_store(self._settings)

    def __enter__(self) -> Trail:
        return self

    def __exit__(self, *_: object) -> None:
        self._store.close()

    def add(self, kind: str, approval_id: str, at: datetime) -> None:
        add_event(self._store, "run-report", kind, approval_request_id=approval_id)
        _backdate_last_event(self._settings, at)

    def summary(self, since: datetime) -> DecisionSummary:
        return gateway_service(self._settings, self._store).decisions.decision_summary(
            since=since, kind="create_linear_issue"
        )


def test_a_retry_after_midnight_does_not_move_a_proposal_into_the_new_day(tmp_path: Path) -> None:
    """Proposes at 23:58, retries at 00:01 and approves at 00:02.

    Checks the report from midnight counts no new proposal and no decision time, and the report
    over the whole case counts one proposal decided after 240 seconds.
    """
    trail = Trail(tmp_path)
    trail.add(CREATION.proposed, "case", MIDNIGHT - timedelta(minutes=2))
    trail.add(CREATION.proposed, "case", MIDNIGHT + timedelta(minutes=1))
    trail.add(CREATION.approved, "case", MIDNIGHT + timedelta(minutes=2))
    trail.add(CREATION.executed, "case", MIDNIGHT + timedelta(minutes=2))

    new_day = trail.summary(MIDNIGHT)
    assert (new_day.proposals, new_day.approved, new_day.carried_out) == (0, 0, 0)
    assert new_day.decision_seconds_median is None

    whole = trail.summary(MIDNIGHT - timedelta(minutes=5))
    assert (whole.proposals, whole.approved, whole.carried_out) == (1, 1, 1)
    assert whole.decision_seconds_median == 240


def test_an_issue_created_through_reconciliation_counts_as_created(tmp_path: Path) -> None:
    """Proposes and approves one creation whose issue an operator reconciled, and another the
    gateway executed.

    Checks the report read from the audit trail counts both issues as created.
    """
    with Trail(tmp_path) as trail:
        for approval_id, created in (
            ("executed", CREATION.executed),
            ("found", CREATION.reconciled),
        ):
            trail.add(CREATION.proposed, approval_id, MIDNIGHT + timedelta(minutes=1))
            trail.add(CREATION.approved, approval_id, MIDNIGHT + timedelta(minutes=2))
            trail.add(created, approval_id, MIDNIGHT + timedelta(minutes=3))
        summary = trail.summary(MIDNIGHT)

    assert summary.carried_out == 2


@pytest.mark.named_runs
def test_a_decision_during_the_report_does_not_make_a_proposal_expired(tmp_path: Path) -> None:
    """Has an operator approve the only proposal, through another connection, between the report's
    two reads.

    Checks the report shows one moment: the proposal is still open in it, and counted as approved
    in the next. It never appears as expired undecided.
    """
    service = gateway_service(gateway_settings(tmp_path))
    request = CreateLinearIssueRequest(**proposal_payload())
    caller = CallerIdentity(user_id="agent")
    proposed = service.proposals.answer(request=request, caller=caller)
    approval_id = proposed.approval_request_id
    elsewhere = gateway_service(gateway_settings(tmp_path))
    read = service.store.list_events_of_types

    def approved_right_after(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        events = read(*args, **kwargs)
        proposal = elsewhere.decisions.inspect_approval(approval_id)
        if proposal.status == "pending_approval":
            elsewhere.decisions.approve(
                approval_request_id=approval_id,
                decision=ApprovalDecision(
                    request_hash=proposal.request_hash, justification="Reviewed it"
                ),
                approver_id=OPERATOR_ID,
            )
        return events

    since = datetime.now(UTC) - timedelta(hours=1)
    with patch.object(service.store, "list_events_of_types", approved_right_after):
        during = service.decisions.decision_summary(since=since, kind="create_linear_issue")
    assert (during.proposals, during.open, during.expired_undecided) == (1, 1, 0)
    after = service.decisions.decision_summary(since=since, kind="create_linear_issue")
    assert (after.approved, after.open, after.expired_undecided) == (1, 0, 0)


def test_a_proposal_made_again_after_expiry_is_a_new_one(tmp_path: Path) -> None:
    """Lets a proposal made before midnight expire, and makes the same request again after it,
    which gives it a new approval id. Retries the new one once.

    Checks the new day counts the new proposal once, timed from when it was made.
    """
    trail = Trail(tmp_path)
    trail.add(CREATION.proposed, "expired", MIDNIGHT - timedelta(minutes=20))
    trail.add(CREATION.proposed, "renewed", MIDNIGHT + timedelta(minutes=1))
    trail.add(CREATION.proposed, "renewed", MIDNIGHT + timedelta(minutes=3))
    trail.add(CREATION.rejected, "renewed", MIDNIGHT + timedelta(minutes=4))

    new_day = trail.summary(MIDNIGHT)
    assert (new_day.proposals, new_day.rejected) == (1, 1)
    assert new_day.decision_seconds_median == 180
    assert trail.summary(MIDNIGHT - timedelta(hours=1)).proposals == 2


def test_the_window_starts_exactly_where_it_says(tmp_path: Path) -> None:
    """Proposes half a second before the window and exactly at its start, and retries both.

    Checks only the second belongs to the window: the stored text is read a second early, and the
    parsed times decide.
    """
    trail = Trail(tmp_path)
    trail.add(CREATION.proposed, "before", MIDNIGHT - timedelta(milliseconds=500))
    trail.add(CREATION.proposed, "at", MIDNIGHT)
    for approval_id in ("before", "at"):
        trail.add(CREATION.proposed, approval_id, MIDNIGHT + timedelta(minutes=1))

    assert trail.summary(MIDNIGHT).proposals == 1


def test_the_summary_counts_each_proposal_with_its_own_decision() -> None:
    """Summarizes a hand-written trail with known times.

    Three proposals are decided after 60 s, 600 s and 120 s; one is still open; one expired
    undecided; one was proposed before the window and decided inside it. One of the decided was
    proposed twice, and a duplicate was prevented on each side of the window start. Checks the
    counts, the rejection rate, a median of 120 s and a p90 of 600 s by nearest rank, and that the
    proposal from before the window counts for nothing, not even its decision.
    """
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    def event(kind: str, approval_id: str, seconds: float) -> dict[str, Any]:
        return {
            "event_type": kind,
            "details": {"approval_request_id": approval_id},
            "created_at": start + timedelta(seconds=seconds),
        }

    trail = [
        event(CREATION.proposed, "before", -60),
        event(CREATION.existing_case, "before", -30),
        event(CREATION.proposed, "fast", 0),
        event(CREATION.proposed, "slow", 0),
        event(CREATION.proposed, "middle", 0),
        event(CREATION.proposed, "fast", 30),
        event(CREATION.proposed, "waiting", 10),
        event(CREATION.proposed, "lapsed", 10),
        event(CREATION.approved, "before", 20),
        event(CREATION.approved, "fast", 60),
        event(CREATION.executed, "fast", 61),
        event(CREATION.approved, "middle", 120),
        event(CREATION.reconciled, "middle", 400),
        event(CREATION.existing_case, "waiting", 500),
        event(CREATION.rejected, "slow", 600),
    ]

    summary = measures.summarize(
        trail,
        names=CREATION,
        open_approval_ids={"waiting"},
        since=start,
        until=start + timedelta(hours=1),
    )

    assert (summary.proposals, summary.approved, summary.rejected) == (5, 2, 1)
    assert (summary.open, summary.expired_undecided) == (1, 1)
    assert summary.rejection_rate == pytest.approx(1 / 3)
    assert (summary.decision_seconds_median, summary.decision_seconds_p90) == (120, 600)
    assert (summary.duplicates_prevented, summary.carried_out) == (1, 2)


@pytest.mark.named_runs
def test_the_decision_summary_reports_what_operators_did(
    client: TestClient, tmp_path: Path
) -> None:
    """Drives one proposal to an issue, rejects one, leaves one open for a source case that a
    later run raises again, and lets one expire undecided.

    Checks the summary reports each of them once, a rejection rate of one half, the
    prevented duplicate and the one issue, that a window starting later counts nothing, and that
    the operator's summary page shows the same.
    """
    approved = propose(client, run_id="run-approved")
    operator_approve(client, approved)
    call_tool(
        client,
        "create_linear_issue",
        {
            **proposal_payload(run_id="run-approved"),
            "approval": {"approval_request_id": approved},
        },
    )
    rejected = propose(client, run_id="run-rejected")
    assert decide(client, rejected, reject=True).status_code == 200
    call_tool(client, "create_linear_issue", for_source("run-open", "Checkout failing"))
    duplicate = call_tool(client, "create_linear_issue", for_source("run-dup", "Payments down"))
    assert duplicate["status"] == "existing_case"
    lapsed = propose(client, run_id="run-lapsed")
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET expires_at = '2000-01-01T00:00:00+00:00' "
        "WHERE approval_request_id = :lapsed",
        lapsed=lapsed,
    )

    decisions = service_of(client).decisions
    summary = decisions.decision_summary(
        since=datetime.now(UTC) - timedelta(days=30), kind="create_linear_issue"
    )
    assert (summary.proposals, summary.approved, summary.rejected, summary.open) == (4, 1, 1, 1)
    assert summary.expired_undecided == 1
    assert summary.rejection_rate == 0.5
    assert summary.decision_seconds_median is not None and summary.decision_seconds_median >= 0
    assert (summary.duplicates_prevented, summary.carried_out) == (1, 1)
    assert (
        decisions.decision_summary(since=datetime.now(UTC), kind="create_linear_issue").proposals
        == 0
    )

    page = client.get("/operator/summary").text
    assert "<tr><th>Proposals</th><td>4</td></tr>" in page
    assert "<tr><th>Rejected of decided</th><td>50%</td></tr>" in page


def test_the_summary_page_is_for_signed_in_operators_and_known_windows(
    client: TestClient,
) -> None:
    """Opens the summary page without a session, with the agent's credential, and with a window
    the page does not offer.

    Checks the first two lead to the sign-in, and the last to the default window, rather than to a
    report over a window nobody chose.
    """
    assert client.get("/operator/summary", follow_redirects=False).headers["location"] == (
        "/operator/login?next=/operator/summary"
    )
    sign_in(client)
    for days in ("7", "90"):
        assert f"{days} days" in client.get("/operator/summary", params={"days": days}).text
    odd = client.get("/operator/summary", params={"days": "3650"}, follow_redirects=False)
    assert odd.status_code == 303 and odd.headers["location"] == "/operator/summary"


def test_the_summary_page_reports_each_kind_under_its_title(client: TestClient) -> None:
    """Opens the summary page as an operator.

    Checks it holds one report, for the one kind of operation there is, under the kind's title,
    and offers the other windows once.
    """
    sign_in(client)

    page = client.get("/operator/summary").text

    assert page.count("<h2>") == 1
    assert "<h2>Creating Linear issues</h2><p>Proposals made from " in page
    assert page.count("Other windows:") == 1


@pytest.mark.named_runs
def test_a_run_that_asks_again_is_one_prevented_duplicate(client: TestClient) -> None:
    """Has one run raise a case that already has an operation three times, and another run once.

    Checks the report counts two duplicates that were not made, and not four calls.
    """
    call_tool(client, "create_linear_issue", for_source("run-first", "Checkout failing"))
    for run_id in ("run-again", "run-again", "run-again", "run-other"):
        raised = call_tool(client, "create_linear_issue", for_source(run_id, "Payments down"))
        assert raised["status"] == "existing_case"
    since = datetime.now(UTC) - timedelta(days=1)
    summary = service_of(client).decisions.decision_summary(since=since, kind="create_linear_issue")
    assert summary.duplicates_prevented == 2


def test_a_withdrawn_approval_counts_as_a_rejection_timed_from_the_first_answer() -> None:
    """Summarizes a proposal approved after 30 s and withdrawn after 90 s.

    Checks it counts as rejected, and that its decision time is the 30 s until somebody first
    answered it.
    """
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    trail = [
        {"event_type": kind, "details": {"approval_request_id": "a"}, "created_at": at}
        for kind, at in (
            (CREATION.proposed, start),
            (CREATION.approved, start + timedelta(seconds=30)),
            (CREATION.rejected, start + timedelta(seconds=90)),
        )
    ]

    summary = measures.summarize(
        trail,
        names=CREATION,
        open_approval_ids=set(),
        since=start,
        until=start + timedelta(hours=1),
    )

    assert (summary.approved, summary.rejected, summary.rejection_rate) == (0, 1, 1.0)
    assert summary.decision_seconds_median == 30
