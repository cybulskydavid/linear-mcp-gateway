"""Which proposals a reporting window counts, and how long their decisions took."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from proxy.core import measures
from proxy.core.audit import OperationEvents
from proxy.core.decisions import ApprovalDecision
from proxy.core.measures import DecisionSummary
from proxy.identity.persons import CallerIdentity
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import database_engine
from proxy.settings import ProxySettings
from support import measures_oracle, postgres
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
    read_state,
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
        self.settings = gateway_settings(tmp_path)
        self._store = gateway_store(self.settings)

    def __enter__(self) -> Trail:
        return self

    def __exit__(self, *_: object) -> None:
        self._store.close()

    def add(self, kind: str, approval_id: str, at: datetime, run_id: str = "run-report") -> None:
        add_event(self._store, run_id, kind, approval_request_id=approval_id)
        _backdate_last_event(self.settings, at)

    def open_proposal(self, run_id: str) -> str:
        """Proposes a creation as an agent does, which leaves a proposal waiting to be decided."""
        return (
            gateway_service(self.settings, self._store)
            .proposals.answer(
                request=CreateLinearIssueRequest(**proposal_payload(run_id=run_id)),
                caller=CallerIdentity(user_id="agent"),
            )
            .approval_request_id
        )

    def summary(self, since: datetime) -> DecisionSummary:
        """The report from `since`, once it is checked to equal what the pattern, which is the
        summary as first computed in Python, makes of the events the database holds."""
        reported = gateway_service(self.settings, self._store).decisions.decision_summary(
            since=since, kind="create_linear_issue"
        )
        events = [
            {"run_id": run_id, "event_type": kind, "details": details, "created_at": at}
            for run_id, kind, details, at in read_state(
                self.settings,
                "SELECT run_id, event_type, details, created_at FROM run_events "
                "WHERE event_type = ANY(:types) ORDER BY id",
                types=list(measures.event_types(CREATION)),
            )
        ]
        open_ids = {
            approval_id
            for (approval_id,) in read_state(
                self.settings,
                "SELECT approval_request_id FROM operations "
                "WHERE state = 'pending_approval' AND expires_at > now()",
            )
        }
        assert reported == measures_oracle.summarize(
            events,
            names=CREATION,
            open_approval_ids=open_ids,
            since=reported.since,
            until=reported.until,
        )
        return reported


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


def test_the_report_is_read_in_one_statement(tmp_path: Path) -> None:
    """Reads the report with every statement of the audit trail and the operations the database
    receives noted.

    Checks it is one. A proposal decided while the report is read must not be neither open nor
    decided, and be reported as expired undecided, which holds only if what is open and what is
    decided are counted from one moment.
    """
    service = gateway_service(gateway_settings(tmp_path))
    statements: list[str] = []

    def noted(connection: Any, cursor: Any, statement: str, *rest: Any) -> None:
        statements.append(statement)

    event.listen(service.store.engine, "before_cursor_execute", noted)
    try:
        service.decisions.decision_summary(
            since=datetime.now(UTC) - timedelta(hours=1), kind="create_linear_issue"
        )
    finally:
        event.remove(service.store.engine, "before_cursor_execute", noted)
    service.store.close()

    assert len([one for one in statements if "run_events" in one or "operations" in one]) == 1


@pytest.mark.named_runs
def test_a_proposal_approved_as_the_report_is_read_is_counted_approved(tmp_path: Path) -> None:
    """Proposes, then has another connection approve the proposal just before the report reads the
    database, after the report has fixed the end of its window.

    Checks the report counts the proposal approved, not as expired without a decision.
    """
    settings = gateway_settings(tmp_path)
    service, other = gateway_service(settings), gateway_service(settings)
    approval_id = service.proposals.answer(
        request=CreateLinearIssueRequest(**proposal_payload(run_id="run-report")),
        caller=CallerIdentity(user_id="agent"),
    ).approval_request_id
    measure = service.store.measure_decisions

    def approving_first(*args: Any, **kwargs: Any) -> dict[str, Any]:
        other.decisions.approve(
            approval_request_id=approval_id,
            decision=ApprovalDecision(
                request_hash=other.decisions.inspect_approval(approval_id).request_hash,
                justification="Reviewed it",
            ),
            approver_id=OPERATOR_ID,
        )
        return measure(*args, **kwargs)

    try:
        with patch.object(service.store, "measure_decisions", approving_first):
            summary = service.decisions.decision_summary(
                since=datetime.now(UTC) - timedelta(hours=1), kind="create_linear_issue"
            )
    finally:
        service.store.close()
        other.store.close()

    assert (summary.proposals, summary.approved, summary.open, summary.expired_undecided) == (
        1,
        1,
        0,
        0,
    )


def test_a_decision_recorded_by_a_replica_whose_clock_runs_ahead_is_counted(tmp_path: Path) -> None:
    """Proposes and approves two proposals five minutes apart, one by the time of the database and
    one, both its events, by the time of a replica whose clock runs ahead of it, so the events are
    dated after the moment the report is read.

    Checks the report counts both proposals, both approvals, and the five minutes each took.
    """
    now = datetime.now(UTC)
    with Trail(tmp_path) as trail:
        trail.add(CREATION.proposed, "on-time", now - timedelta(minutes=1))
        trail.add(CREATION.approved, "on-time", now + timedelta(minutes=4))
        trail.add(CREATION.proposed, "ahead", now + timedelta(minutes=1))
        trail.add(CREATION.approved, "ahead", now + timedelta(minutes=6))
        summary = trail.summary(now - timedelta(hours=1))

    assert (summary.proposals, summary.approved) == (2, 2)
    assert summary.decision_seconds_median == 300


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


@pytest.mark.named_runs
def test_the_summary_counts_each_proposal_with_its_own_decision(tmp_path: Path) -> None:
    """Records a hand-written trail with known times.

    Three proposals are decided after 60 s, 600 s and 120 s; one is still open; one expired
    undecided; one was proposed before the window and decided inside it. One of the decided was
    proposed twice, and a duplicate was prevented on each side of the window start. Checks the
    counts, the rejection rate, a median of 120 s and a p90 of 600 s by nearest rank, that an issue
    both executed and reconciled counts once, and that the proposal from before the window counts
    for nothing, not even its decision.
    """
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    with Trail(tmp_path) as trail:
        waiting = trail.open_proposal("run-waiting")
        for kind, approval_id, seconds in (
            (CREATION.proposed, "before", -60),
            (CREATION.existing_case, "before", -30),
            (CREATION.proposed, "fast", 0),
            (CREATION.proposed, "slow", 0),
            (CREATION.proposed, "middle", 0),
            (CREATION.proposed, "fast", 30),
            (CREATION.proposed, "lapsed", 10),
            (CREATION.approved, "before", 20),
            (CREATION.approved, "fast", 60),
            (CREATION.executed, "fast", 61),
            (CREATION.reconciled, "fast", 62),
            (CREATION.approved, "middle", 120),
            (CREATION.reconciled, "middle", 400),
            (CREATION.existing_case, waiting, 500),
            (CREATION.rejected, "slow", 600),
        ):
            trail.add(kind, approval_id, start + timedelta(seconds=seconds))
        summary = trail.summary(start)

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
    that the report says when it was read and not that its window ends then, and offers the other
    windows once.
    """
    sign_in(client)

    page = client.get("/operator/summary").text

    assert page.count("<h2>") == 1
    assert "<h2>Creating Linear issues</h2><p>Proposals made from " in page
    assert ", read at " in page and " to 20" not in page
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


def test_a_withdrawn_approval_counts_as_a_rejection_timed_from_the_first_answer(
    tmp_path: Path,
) -> None:
    """Records a proposal approved after 30 s and withdrawn after 90 s.

    Checks it counts as rejected, and that its decision time is the 30 s until somebody first
    answered it.
    """
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    with Trail(tmp_path) as trail:
        for kind, seconds in (
            (CREATION.proposed, 0),
            (CREATION.approved, 30),
            (CREATION.rejected, 90),
        ):
            trail.add(kind, "a", start + timedelta(seconds=seconds))
        summary = trail.summary(start)

    assert (summary.approved, summary.rejected, summary.rejection_rate) == (0, 1, 1.0)
    assert summary.decision_seconds_median == 30


def test_the_last_of_two_decisions_is_the_outcome_and_the_first_sets_the_time(
    tmp_path: Path,
) -> None:
    """Records proposals answered twice: one approved and then rejected, one rejected and then
    approved, one approved twice, and one rejected after an approval before it; and one whose
    only decision came before the window.

    Checks each counts once, as its last decision, timed to its first one inside the window; that
    a decision before the window is not one; and that a window starting later leaves out the
    proposal made before it, with its decisions.
    """
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    with Trail(tmp_path) as trail:
        for kind, approval_id, seconds in (
            (CREATION.proposed, "withdrawn", 0),
            (CREATION.proposed, "changed", 0),
            (CREATION.proposed, "repeated", 0),
            (CREATION.proposed, "early", -30),
            (CREATION.proposed, "odd", 0),
            (CREATION.approved, "withdrawn", 30),
            (CREATION.rejected, "withdrawn", 90),
            (CREATION.rejected, "changed", 20),
            (CREATION.approved, "changed", 50),
            (CREATION.approved, "repeated", 40),
            (CREATION.approved, "repeated", 70),
            (CREATION.approved, "early", -10),
            (CREATION.rejected, "early", 15),
            (CREATION.approved, "odd", -100),
        ):
            trail.add(kind, approval_id, start + timedelta(seconds=seconds))
        whole = trail.summary(start - timedelta(seconds=40))
        later = trail.summary(start)

    assert (whole.proposals, whole.approved, whole.rejected) == (5, 2, 2)
    assert (whole.decision_seconds_median, whole.decision_seconds_p90) == (20, 40)
    assert whole.expired_undecided == 1
    assert (later.proposals, later.approved, later.rejected) == (4, 2, 1)


def test_each_pair_of_run_and_case_counts_once_among_the_duplicates_prevented(
    tmp_path: Path,
) -> None:
    """Records a run raising a case that has an operation three times, another run raising it
    once, the first run raising a second case, and a duplicate before the window.

    Checks the report counts each pair of run and case once, which is three, and none of them as
    a proposal.
    """
    with Trail(tmp_path) as trail:
        for run_id, approval_id, minutes in (
            ("run-first", "case-1", -90),
            ("run-first", "case-1", 1),
            ("run-first", "case-1", 2),
            ("run-first", "case-1", 3),
            ("run-other", "case-1", 4),
            ("run-first", "case-2", 5),
        ):
            trail.add(
                CREATION.existing_case,
                approval_id,
                MIDNIGHT + timedelta(minutes=minutes),
                run_id=run_id,
            )
        summary = trail.summary(MIDNIGHT)

    assert (summary.duplicates_prevented, summary.proposals) == (3, 0)


@pytest.mark.named_runs
def test_proposals_waiting_and_lapsed_are_told_apart_by_the_operations_table(
    tmp_path: Path,
) -> None:
    """Proposes three creations as an agent does, lets one expire, has one rejected, and leaves
    one waiting.

    Checks the report has one still open, one expired undecided and one rejected, of three
    proposals.
    """
    with Trail(tmp_path) as trail:
        trail.open_proposal("run-waiting")
        lapsed = trail.open_proposal("run-lapsed")
        rejected = trail.open_proposal("run-rejected")
        change_state(
            trail.settings,
            "UPDATE operations SET expires_at = '2000-01-01T00:00:00+00:00' "
            "WHERE approval_request_id = :lapsed",
            lapsed=lapsed,
        )
        trail.add(CREATION.rejected, rejected, datetime.now(UTC))
        summary = trail.summary(datetime.now(UTC) - timedelta(hours=1))

    assert (summary.proposals, summary.open, summary.expired_undecided) == (3, 1, 1)
    assert (summary.rejected, summary.approved) == (1, 0)


def test_a_window_without_decisions_has_no_times_and_no_rate(tmp_path: Path) -> None:
    """Reads the report over a window with nothing in it, and over one with a proposal that has
    no decision.

    Checks the counts are zero, and the rejection rate, the median and the 90th percentile are
    none, not zero.
    """
    with Trail(tmp_path) as trail:
        trail.add(CREATION.proposed, "undecided", MIDNIGHT + timedelta(minutes=1))
        empty = trail.summary(MIDNIGHT + timedelta(hours=1))
        undecided = trail.summary(MIDNIGHT)

    assert (empty.proposals, empty.approved, empty.rejected, empty.open) == (0, 0, 0, 0)
    assert (empty.rejection_rate, empty.decision_seconds_median) == (None, None)
    assert undecided.proposals == 1
    assert (undecided.rejection_rate, undecided.decision_seconds_p90) == (None, None)


def test_the_report_equals_the_pattern_over_many_proposals(tmp_path: Path) -> None:
    """Records the events of 150 proposals at random microseconds over twenty days, some made
    again, some decided twice, some carried out, with duplicates from forty runs, and reads the
    report over five windows.

    Checks each report equals what the pattern makes of the same events, so the times to decide
    come out of the database as nearest rank gives them, to the last bit.
    """
    chance = random.Random(7)
    first = datetime(2026, 11, 20, tzinfo=UTC)

    def somewhere(after: datetime, seconds: float) -> datetime:
        return after + timedelta(seconds=chance.uniform(0, seconds))

    events: list[tuple[datetime, str, str, str]] = []
    for number in range(150):
        approval_id, made = f"case-{number}", somewhere(first, 20 * 86400)
        events.append((made, CREATION.proposed, approval_id, "run-report"))
        if chance.random() < 0.3:
            events.append((somewhere(made, 86400), CREATION.proposed, approval_id, "run-report"))
        for _ in range(chance.choice([0, 1, 1, 1, 2])):
            decision = chance.choice([CREATION.approved, CREATION.rejected])
            events.append((somewhere(made, 40000), decision, approval_id, "run-report"))
        if chance.random() < 0.4:
            carried = chance.choice([CREATION.executed, CREATION.reconciled])
            events.append((somewhere(made, 50000), carried, approval_id, "run-report"))
        for _ in range(chance.choice([0, 0, 1, 2])):
            run_id = f"run-{chance.randrange(40)}"
            events.append((somewhere(made, 60000), CREATION.existing_case, approval_id, run_id))
    events.sort(key=lambda event: event[0])

    with Trail(tmp_path) as trail:
        change_state(
            trail.settings,
            "INSERT INTO run_events (run_id, trace_id, caller_id, event_type, details, created_at) "
            "SELECT run_id, 'trace', 'agent', event_type, "
            "jsonb_build_object('approval_request_id', approval_id), created_at "
            "FROM jsonb_to_recordset(CAST(:events AS jsonb)) AS t(n int, run_id text, "
            "event_type text, approval_id text, created_at timestamptz) ORDER BY n",
            events=json.dumps(
                [
                    {
                        "n": n,
                        "run_id": run_id,
                        "event_type": kind,
                        "approval_id": approval_id,
                        "created_at": at.isoformat(),
                    }
                    for n, (at, kind, approval_id, run_id) in enumerate(events)
                ]
            ),
        )
        reports = [trail.summary(first + timedelta(days=days)) for days in (0, 4, 9, 14, 19)]

    assert [report.proposals for report in reports] == sorted(
        (report.proposals for report in reports), reverse=True
    )
    assert all(report.decision_seconds_p90 is not None for report in reports[:3])
