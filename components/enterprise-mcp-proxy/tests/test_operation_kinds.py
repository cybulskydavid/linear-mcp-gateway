"""Only an operation's own kind acts on it: another kind's request and result can mean something
else, so every path that acts on a stored operation refuses one of another kind."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from proxy.background.resumption import ApprovalResumer
from proxy.core.audit import OperationEvents
from proxy.core.decisions import ApprovalDecision, Decisions, OperatorDecisions
from proxy.core.errors import OperationConflict, OwnProposal
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind, Routed
from proxy.core.operation import OTHER_KIND, identify
from proxy.core.settlement import (
    ClosingDecision,
    OperationSettlement,
    ReconciliationDecision,
    ReconciliationOutcome,
    Settlements,
)
from proxy.integrations.linear.errors import LinearUnavailable
from proxy.integrations.linear.models import AdapterIssue, LinearIssue
from proxy.integrations.linear.operation_identity import operation_description
from proxy.interfaces.mcp.tools import create_linear_issue as creation_tool
from proxy.interfaces.operator_web import kinds as operator_kinds
from proxy.interfaces.operator_web import views
from proxy.interfaces.operator_web.actions import OperatorActions
from proxy.interfaces.operator_web.kinds.create_linear_issue import CreationPages
from proxy.operations.create_linear_issue.kind import CreateLinearIssue
from proxy.persistence import ProxyStore, StoredOperation
from proxy.settings import ProxySettings
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    AGENT_ID,
    OPERATOR_ID,
    TEAM_ID,
    add_event,
    agent_client,
    approve_without_executing,
    call_tool,
    change_state,
    close,
    decide,
    for_source,
    gateway_settings,
    linear_holding,
    operator_approve,
    proposal_payload,
    propose,
    read_state,
    reconcile,
    rpc,
    service_of,
    sign_in,
    stored,
    wait_for_state,
)

# The name another kind of operation stores its operations under.
ANOTHER_KIND = "file_linear_ticket"

# The refusal as an operator's page shows it: the whole paragraph, so a reason added to it shows.
_refusal = f"<p>{html.escape(OTHER_KIND)}</p>"


def _of_another_kind(tmp_path: Path, approval_id: str, **changes: str) -> None:
    """Files the stored operation under another kind, as that kind would have stored it."""
    assignments = "".join(f", {column} = :{column}" for column in changes)
    assert (
        change_state(
            gateway_settings(tmp_path),
            f"UPDATE operations SET tool_name = :tool{assignments} "
            "WHERE approval_request_id = :approval_id",
            tool=ANOTHER_KIND,
            approval_id=approval_id,
            **changes,
        )
        == 1
    )


@pytest.mark.named_runs
def test_an_operator_can_neither_approve_nor_reject_another_kinds_proposal(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes a creation, then files it under another kind of operation.

    Checks an approval and a rejection are both refused with the reason, nothing is sent to
    Linear, the proposal stays waiting, and its page offers no decision.
    """
    approval_id = propose(client)
    _of_another_kind(tmp_path, approval_id)

    with patch.object(MockLinearAdapter, "create_issue") as create:
        approved = decide(client, approval_id)
        rejected = decide(client, approval_id, reject=True)
    page = client.get(f"/operator/proposals/{approval_id}")

    create.assert_not_called()
    for refused in (approved, rejected):
        assert refused.status_code == 409 and _refusal in refused.text
    assert stored(client, approval_id).state.value == "pending_approval"
    assert "cannot be read" in page.text and 'name="decision"' not in page.text


def _listed_as(page: str, approval_id: str) -> str:
    """What an operator's list calls the operation: the text of its link."""
    found = re.search(rf'<a href="/operator/proposals/{re.escape(approval_id)}">([^<]*)</a>', page)
    assert found is not None
    return found.group(1)


@pytest.mark.named_runs
def test_an_operation_of_another_kind_is_listed_as_one_that_cannot_be_read(
    client: TestClient, tmp_path: Path
) -> None:
    """Approves a creation without carrying it out, then files it under another kind of operation.

    Checks the operators' list of approvals not carried out names it as one that cannot be read,
    as its page does, and not by the title its request holds.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)
    _of_another_kind(tmp_path, approval_id)
    sign_in(client)

    assert _listed_as(client.get("/operator").text, approval_id) == "(cannot be read)"


@pytest.mark.named_runs
def test_an_approval_of_another_kind_is_not_carried_out(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Approves a creation without carrying it out, as a stop leaves it, files it under another
    kind of operation, and has the gateway resume it.

    Checks nothing is sent to Linear, the approval stays as it was, and the log says why.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)
    _of_another_kind(tmp_path, approval_id)

    with (
        patch.object(MockLinearAdapter, "create_issue") as create,
        caplog.at_level(logging.WARNING, logger="proxy.core.execution"),
    ):
        blocked = service_of(client).execution.run_stored(approval_id)

    create.assert_not_called()
    assert blocked is None
    kept = stored(client, approval_id)
    assert (kept.state.value, kept.used_at) == ("approved", None)
    assert (
        "An approval is of another kind of operation, for a target this gateway does not serve, "
        f"or its request cannot be read; it is not carried out approval_request_id={approval_id}"
    ) in caplog.messages


@pytest.mark.named_runs
def test_an_operation_of_another_kind_is_neither_reconciled_nor_closed(
    client: TestClient, tmp_path: Path
) -> None:
    """Loses Linear's answer to an approved creation, then files the operation under another kind
    of operation, claimed long enough ago to be closed.

    Checks reconciling and closing it are both refused with the reason before Linear is asked for
    any issue, and the operation stays unknown.
    """
    approval_id = propose(client)
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        decide(client, approval_id)
    assert stored(client, approval_id).state.value == "unknown"
    _of_another_kind(tmp_path, approval_id, used_at="2026-01-01T00:00:00+00:00")

    with patch.object(MockLinearAdapter, "get_issue") as read:
        reconciled = reconcile(client, approval_id)
        closed = close(client, approval_id)

    read.assert_not_called()
    for refused in (reconciled, closed):
        assert refused.status_code == 409 and _refusal in refused.text
    assert stored(client, approval_id).state.value == "unknown"


@pytest.mark.named_runs
def test_a_settled_operation_of_another_kind_is_refused_as_settled(
    client: TestClient, tmp_path: Path
) -> None:
    """Carries out an approved creation, then files the operation under another kind of operation.

    Checks reconciling and closing it are refused because its outcome is no longer open, the
    reason any settled operation gets, before its kind is looked at, and nothing reads Linear.
    """
    approval_id = propose(client)
    decide(client, approval_id)
    assert stored(client, approval_id).state.value == "completed"
    _of_another_kind(tmp_path, approval_id)

    with patch.object(MockLinearAdapter, "get_issue") as read:
        reconciled = reconcile(client, approval_id)
        closed = close(client, approval_id)

    read.assert_not_called()
    for refused, to_be in ((reconciled, "reconciled"), (closed, "closed")):
        assert refused.status_code == 409
        assert f"<p>Only executing or unknown operations can be {to_be}</p>" in refused.text
    assert stored(client, approval_id).state.value == "completed"


@pytest.mark.named_runs
def test_a_kinds_own_settlement_refuses_an_operation_of_another_kind(
    client: TestClient, tmp_path: Path
) -> None:
    """Loses Linear's answer to an approved creation, files the operation under another kind of
    operation, claimed long enough ago to be closed, and hands it to the creation's own settlement
    past the service, which would send it to its own kind's.

    Checks reconciling and closing it are both refused with the reason before Linear is asked for
    any issue, and the operation stays unknown.
    """
    approval_id = propose(client)
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        decide(client, approval_id)
    _of_another_kind(tmp_path, approval_id, used_at="2026-01-01T00:00:00+00:00")
    service = service_of(client)
    settlement = OperationSettlement(
        settings=service.settings, store=service.store, kind=service.execution.kind
    )

    with patch.object(MockLinearAdapter, "get_issue") as read:
        with pytest.raises(OperationConflict) as reconciled:
            settlement.reconcile(
                approval_request_id=approval_id,
                decision=ReconciliationDecision(),
                approver_id="operator",
            )
        with pytest.raises(OperationConflict) as closed:
            settlement.close(
                approval_request_id=approval_id,
                decision=ClosingDecision(justification="The issue was never created in Linear."),
                approver_id="operator",
            )

    read.assert_not_called()
    assert str(reconciled.value) == str(closed.value) == OTHER_KIND
    assert stored(client, approval_id).state.value == "unknown"


def test_each_operation_reaches_its_own_kinds_part_and_no_other() -> None:
    """Puts two kinds' parts together by their names and asks for the part of an operation of
    each, then of one stored under a name no kind has.

    Checks each operation gets its own kind's part, the unknown name is refused with the reason,
    and the parts are gone through in the order they were given.
    """
    parts = ByKind({"create_linear_issue": "creation", ANOTHER_KIND: "other"})

    assert parts.of(SimpleNamespace(tool_name=ANOTHER_KIND)) == "other"
    assert parts.of(SimpleNamespace(tool_name="create_linear_issue")) == "creation"
    with pytest.raises(OperationConflict) as refused:
        parts.of(SimpleNamespace(tool_name="file_linear_issue"))
    assert str(refused.value) == OTHER_KIND
    assert list(parts) == ["creation", "other"]


def test_two_kinds_requests_of_one_form_from_one_caller_are_two_operations() -> None:
    """Identifies one stored form from one caller for two kinds keyed by their names, and for the
    kind keyed before there were kinds.

    Checks the three share the request's hash, which binds what is approved, and have three keys,
    so neither kind's retry can find the other's operation.
    """
    payload: dict[str, object] = {"title": "One form", "team_id": "team"}

    first = identify(payload, caller_id="agent", kind_name="create_linear_issue")
    second = identify(payload, caller_id="agent", kind_name=ANOTHER_KIND)
    unnamed = identify(payload, caller_id="agent", kind_name=None)

    assert first.request_hash == second.request_hash == unnamed.request_hash
    assert len({first.key, second.key, unnamed.key}) == 3


def test_no_caller_s_unnamed_key_is_a_named_kind_s() -> None:
    """Identifies one stored form for a kind keyed by its name, and for the kind keyed without one
    from a caller whose id is that name and the first caller's id, one line apart.

    Checks the two keys differ: written as lines, the kind's name, the caller and the request hash
    would make the same text for both, and a retry of one would find the other's operation.
    """
    payload: dict[str, object] = {"title": "One form", "team_id": "team"}

    named = identify(payload, caller_id="agent", kind_name=ANOTHER_KIND)
    unnamed = identify(payload, caller_id=f"{ANOTHER_KIND}\nagent", kind_name=None)

    assert named.key != unnamed.key


@pytest.mark.named_runs
def test_a_kind_keyed_by_its_name_stores_its_operations_under_such_keys(client: TestClient) -> None:
    """Has the creation's kind key its operations by its name, as a kind added later does, and
    proposes a creation.

    Checks the operation is stored under the key that holds the kind's name, and its request hash
    is the one the stored request has, whatever the key.
    """
    with patch.object(CreateLinearIssue, "keyed_by_name", True):
        approval_id = propose(client)

    operation = stored(client, approval_id)
    assert operation.request is not None
    named = identify(operation.request, caller_id=AGENT_ID, kind_name="create_linear_issue")
    assert (operation.idempotency_key, operation.request_hash) == (named.key, named.request_hash)


@pytest.mark.named_runs
def test_the_queue_lists_no_proposal_of_a_kind_this_gateway_does_not_have(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Proposes two creations and files the first under another kind of operation, which this
    gateway does not have.

    Checks the operators' queue lists only the second, and the log says why the first is missing.
    """
    first = propose(client, run_id="run-first")
    second = propose(client, run_id="run-second")
    _of_another_kind(tmp_path, first)

    with caplog.at_level(logging.ERROR, logger="proxy.core.decisions"):
        queue = service_of(client).decisions.pending_proposals(limit=50)

    assert [waiting.approval_request_id for waiting in queue.proposals] == [second]
    assert (
        "A waiting proposal is of a kind of operation this gateway does not have "
        f"approval_request_id={first}"
    ) in caplog.messages


@pytest.mark.named_runs
def test_ones_own_proposal_of_another_kind_is_refused_as_ones_own(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes a creation, files it under another kind of operation, and has the person whose
    agent proposed it approve it.

    Checks the approval is refused because the proposal is their own, the reason every kind gives
    first, that the objection a page would show is the same, and the proposal still waits.
    """
    approval_id = propose(client)
    _of_another_kind(tmp_path, approval_id)
    decisions = service_of(client).decisions
    proposal = stored(client, approval_id)

    with pytest.raises(OwnProposal):
        decisions.approve(
            approval_request_id=approval_id,
            decision=ApprovalDecision(
                request_hash=proposal.request_hash, justification="Looks right to me."
            ),
            approver_id=AGENT_ID,
        )

    assert isinstance(decisions.objection_to_approval(proposal, AGENT_ID), OwnProposal)
    assert stored(client, approval_id).state.value == "pending_approval"


class _Ticket(BaseModel):
    """Another kind's entry in the operators' queue."""

    ticket_for: str


class _OtherKindsDecisions:
    """Another kind's decisions, as the operators' decisions see them: what each was asked, and a
    plain answer to it."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def queued(self, operation: StoredOperation) -> _Ticket:
        self.asked.append(("queued", operation.approval_request_id))
        return _Ticket(ticket_for=operation.approval_request_id)

    def reject(self, *, approval_request_id: str, **_: object) -> str:
        self.asked.append(("reject", approval_request_id))
        return "ticket rejected"

    def outcome(self, operation: StoredOperation) -> str:
        self.asked.append(("outcome", operation.approval_request_id))
        return "ticket outcome"

    def approval_status(self, approval_request_id: str) -> str:
        self.asked.append(("status", approval_request_id))
        return "ticket status"

    def carry_out(self, approval_request_id: str) -> str:
        self.asked.append(("carry_out", approval_request_id))
        return "ticket carried out"


class _OtherKindsSettlement:
    """Another kind's settlement, as the operators' settlements see it: what it was asked, and a
    plain answer to it."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def reconcile(self, *, approval_request_id: str, **_: object) -> str:
        self.asked.append(("reconcile", approval_request_id))
        return "ticket settled"


@pytest.mark.named_runs
def test_two_kinds_share_one_queue_and_each_decides_its_own(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes three creations, files the second under another kind of operation, and puts the
    operators' decisions together for both kinds.

    Checks the queue lists the three in the order they were proposed, each by its own kind; and
    that a rejection and a status of the other kind's proposal reach that kind alone, the
    rejection answered and named by it, and a creation's status the creation's.
    """
    first = propose(client, run_id="run-one")
    second = propose(client, run_id="run-two")
    third = propose(client, run_id="run-three")
    _of_another_kind(tmp_path, second)
    service = service_of(client)
    other = _OtherKindsDecisions()
    creation = OperatorDecisions(
        settings=service.settings,
        store=service.store,
        execution=service.execution,
        queue=service.execution.kind,
    )
    decisions = Decisions(
        store=service.store,
        decisions=ByKind({"create_linear_issue": creation, ANOTHER_KIND: other}),
    )

    queue = decisions.pending_proposals(limit=50)
    rejected = decisions.reject_routed(
        approval_request_id=second,
        decision=ApprovalDecision(request_hash="0" * 64, justification="Not to be filed."),
        approver_id=OPERATOR_ID,
    )
    status = decisions.approval_status(second)

    assert rejected == Routed(ANOTHER_KIND, "ticket rejected")
    assert queue.proposals[1] == _Ticket(ticket_for=second)
    assert [queue.proposals[i].approval_request_id for i in (0, 2)] == [first, third]
    assert status == "ticket status"
    assert other.asked == [("queued", second), ("reject", second), ("status", second)]
    assert decisions.approval_status(first).status == "pending_approval"


@pytest.mark.named_runs
def test_what_an_action_led_to_is_named_by_the_kind_that_acted(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes two creations, loses Linear's answer to the second once approved, and files the
    second under another kind of operation. Then puts the operators' decisions and settlements
    together for both kinds, and carries out, tells and settles through them.

    Checks each answer comes from the operation's own kind and is named by it: the other kind's
    carrying out, status, outcome of the operation as read, and settlement by the other kind, and
    the creation's status by the creation. A page shows each answer by the kind it is named by.
    """
    first = propose(client, run_id="run-one")
    second = propose(client, run_id="run-two")
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        decide(client, second)
    _of_another_kind(tmp_path, second)
    service = service_of(client)
    other = _OtherKindsDecisions()
    creation = OperatorDecisions(
        settings=service.settings,
        store=service.store,
        execution=service.execution,
        queue=service.execution.kind,
    )
    decisions = Decisions(
        store=service.store,
        decisions=ByKind({"create_linear_issue": creation, ANOTHER_KIND: other}),
    )
    settling = _OtherKindsSettlement()
    settlements = Settlements(store=service.store, settlements=ByKind({ANOTHER_KIND: settling}))

    carried = decisions.carry_out_routed(second)
    status = decisions.approval_status_routed(second)
    told = decisions.outcome_routed(stored(client, second))
    settled = settlements.reconcile_routed(
        approval_request_id=second,
        decision=ReconciliationDecision(issue_id=None),
        approver_id=OPERATOR_ID,
    )
    own = decisions.approval_status_routed(first)

    assert carried == Routed(ANOTHER_KIND, "ticket carried out")
    assert status == Routed(ANOTHER_KIND, "ticket status")
    assert told == Routed(ANOTHER_KIND, "ticket outcome")
    assert settled == Routed(ANOTHER_KIND, "ticket settled")
    assert own.kind == "create_linear_issue" and own.result.status == "pending_approval"
    assert other.asked == [("carry_out", second), ("status", second), ("outcome", second)]
    assert settling.asked == [("reconcile", second)]


class _FilingTickets(CreateLinearIssue):
    """Another kind of operation, made as the creation is, under a name of its own."""

    name = ANOTHER_KIND


class _FilingTicketsPages(CreationPages):
    """The other kind's operator pages, made as the creation's are, which call it by names of
    their own."""

    title = "Filing tickets"
    carried_out_label = "Tickets filed"


@pytest.mark.named_runs
def test_each_kind_reports_what_it_carried_out_under_its_own_names(client: TestClient) -> None:
    """Carries a creation out through the gateway, and stores another kind's events: two
    proposals, one carried out. Then puts the operators' decisions together for both kinds,
    reports them, and renders the summary page's sections with each kind's pages.

    Checks each kind's report counts its own proposals and what it carried out, and that the page
    shows each under its title, with the kind's own name for what it carried out.
    """
    created = propose(client, run_id="run-created")
    operator_approve(client, created)
    service = service_of(client)
    tickets = OperationEvents(ANOTHER_KIND)
    for approval_id in ("ticket-a", "ticket-b"):
        add_event(service.store, "run-tickets", tickets.proposed, approval_request_id=approval_id)
    add_event(service.store, "run-tickets", tickets.executed, approval_request_id="ticket-a")
    other = _FilingTickets(adapter=MockLinearAdapter(), team_id=service.settings.linear.team_id)
    parts = {
        kind.name: OperatorDecisions(
            settings=service.settings,
            store=service.store,
            execution=OperationExecution(settings=service.settings, store=service.store, kind=kind),
            queue=kind,
        )
        for kind in (service.execution.kind, other)
    }
    decisions = Decisions(store=service.store, decisions=ByKind(parts))

    reports = decisions.decision_summaries(since=datetime.now(UTC) - timedelta(days=1))
    pages = ByKind({"create_linear_issue": CreationPages(), ANOTHER_KIND: _FilingTicketsPages()})
    page = views.summaries(reports, pages)

    assert [(r.kind, r.summary.proposals, r.summary.carried_out) for r in reports] == [
        ("create_linear_issue", 1, 1),
        (ANOTHER_KIND, 2, 1),
    ]
    creation, filing = page.split("<h2>Filing tickets</h2>")
    assert "<h2>Creating Linear issues</h2>" in creation
    assert "<tr><th>Issues created</th><td>1</td></tr>" in creation
    assert "<tr><th>Proposals</th><td>2</td></tr>" in filing
    assert "<tr><th>Tickets filed</th><td>1</td></tr>" in filing
    assert "Issues created" not in filing


@pytest.mark.named_runs
def test_a_queue_page_with_nothing_to_list_leads_on_to_what_follows(tmp_path: Path) -> None:
    """Proposes three creations, files the two oldest under another kind of operation, and opens
    the operators' queue two proposals to a page.

    Checks the first page says nothing on it can be listed, not that nothing waits, and leads to
    the next page, which lists the third.
    """
    settings = gateway_settings(tmp_path)
    with (
        patch("proxy.interfaces.operator_web.PENDING_QUEUE_DEFAULT", 2),
        agent_client(settings) as client,
    ):
        made = [propose(client, run_id=f"run-{number}") for number in range(3)]
        for age, approval_id in enumerate(made):
            change_state(
                settings,
                "UPDATE operations SET created_at = :at WHERE approval_request_id = :id",
                at=datetime.now(UTC) - timedelta(minutes=10 - age),
                id=approval_id,
            )
        for approval_id in made[:2]:
            _of_another_kind(tmp_path, approval_id)
        sign_in(client)

        first = client.get("/operator").text
        following = re.search(r'href="(/operator\?after=[^"]+)">Next page', first)
        assert following is not None
        second = client.get(html.unescape(following[1])).text

    assert "<p>No proposal on this page can be listed; more follow on the next page.</p>" in first
    assert "No proposals are waiting" not in first
    assert made[2] in second


class _Execution:
    """A kind's execution as the resumption sees it: the approvals waiting, and whether its
    integration can be called."""

    def __init__(self, waiting: list[str], *, callable_: bool = True, fails: bool = False) -> None:
        self._waiting = waiting
        self._callable = callable_
        self._fails = fails
        self.resumed: list[str] = []

    def resumable(
        self, approved_before: datetime | None = None, after: tuple[datetime, str] | None = None
    ) -> list[tuple[datetime, str]]:
        if self._fails:
            raise RuntimeError("the database went away")
        return [] if after else [(datetime.now(UTC), one) for one in self._waiting]

    def resume(self, approval_request_id: str) -> bool:
        self.resumed.append(approval_request_id)
        return self._callable


@pytest.mark.parametrize(
    ("fails", "first_resumed"),
    [(False, ["first-1"]), (True, [])],
    ids=["integration cannot be called", "listing fails"],
)
def test_one_kind_that_cannot_resume_leaves_the_next_kinds_approvals_resumed(
    fails: bool, first_resumed: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Has the gateway resume two kinds' approvals when the first kind's integration cannot be
    called, and when listing the first kind's approvals fails.

    Checks the first kind stops at the first approval its integration could not take, or at none,
    only the failure is logged, and every approval of the second kind is still carried out, in
    order.
    """
    first = _Execution(["first-1", "first-2"], callable_=False, fails=fails)
    second = _Execution(["second-1", "second-2"])
    resumer = ApprovalResumer(
        executions=ByKind({"first": first, "second": second}),
        limiter=anyio.CapacityLimiter(1),
        monitor=None,
        interval_seconds=60,
        grace=timedelta(0),
    )

    with caplog.at_level(logging.ERROR, logger="proxy.background.resumption"):
        anyio.run(resumer.resume_approvals)

    assert first.resumed == first_resumed
    assert second.resumed == ["second-1", "second-2"]
    failed = [r.getMessage() for r in caplog.records if r.name == "proxy.background.resumption"]
    assert failed == (["Resuming approvals failed exception_type=RuntimeError"] if fails else [])


@pytest.mark.named_runs
def test_what_an_operation_of_another_kind_made_is_not_reported(
    client: TestClient, tmp_path: Path
) -> None:
    """Has a creation carried out, then files the operation under another kind of operation.

    Checks where it stands is refused with the reason rather than read as this kind's result.
    """
    approval_id = propose(client)
    decide(client, approval_id)
    assert stored(client, approval_id).state.value == "completed"
    _of_another_kind(tmp_path, approval_id)

    with pytest.raises(OperationConflict) as refused:
        service_of(client).decisions.approval_status(approval_id)

    assert str(refused.value) == OTHER_KIND


# How another kind's operation can stand on a source case: still answering it, or having let it
# go, which for this kind's own operation lets a new proposal take the case over.
BOUND = {
    "waiting": {},
    "expired": {"expires_at": "2000-01-01T00:00:00+00:00"},
    "closed": {"state": "closed"},
}


@pytest.mark.parametrize("standing", BOUND)
@pytest.mark.named_runs
def test_a_source_case_answered_by_another_kind_answers_no_creation(
    client: TestClient, tmp_path: Path, standing: str
) -> None:
    """Proposes a creation for a source case, files it under another kind of operation, still
    waiting, expired or closed, then proposes another creation for the same case from a second run.

    Checks the agent is refused with the reason, neither pointed at the other kind's operation as
    if it were a creation nor taking the case over from it: nothing is recorded or proposed for the
    second run, and the other kind's operation stays where it was, bound to the case.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout failing"))
    approval_id = first["approval_request_id"]
    _of_another_kind(tmp_path, approval_id, **BOUND[standing])
    settings = gateway_settings(tmp_path)
    before = read_state(
        settings,
        "SELECT tool_name, state, target_id FROM operations WHERE approval_request_id = :id",
        id=approval_id,
    )

    call_tool(
        client,
        "create_linear_issue",
        for_source("run-b", "Payments broken in production"),
        error=OTHER_KIND,
    )

    assert read_state(settings, "SELECT event_type FROM run_events WHERE run_id = 'run-b'") == []
    assert read_state(settings, "SELECT 1 FROM operations WHERE request->>'run_id' = 'run-b'") == []
    assert (
        read_state(
            settings,
            "SELECT tool_name, state, target_id FROM operations WHERE approval_request_id = :id",
            id=approval_id,
        )
        == before
    )
    assert read_state(settings, "SELECT 1 FROM past_proposals") == []
    bound = read_state(
        settings,
        "SELECT o.approval_request_id FROM source_cases s "
        "JOIN operations o ON o.idempotency_key = s.idempotency_key",
    )
    assert bound == [(approval_id,)]


@pytest.mark.named_runs
def test_only_another_kinds_approval_waiting_asks_nothing_of_the_integration(
    client: TestClient, tmp_path: Path
) -> None:
    """Approves a creation without carrying it out, as a stop leaves it, files it under another
    kind of operation, and has the gateway look for approvals to resume.

    Checks none is found and Linear is not asked whether it can be called, so a refused credential
    cannot hold this kind's approvals back because of another kind's.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)
    _of_another_kind(tmp_path, approval_id)

    with patch.object(MockLinearAdapter, "ensure_ready") as ready:
        waiting = service_of(client).execution.resumable()

    assert waiting == []
    ready.assert_not_called()


def _stored_kind(settings: ProxySettings, approval_id: str) -> str:
    """The kind an operation is stored under."""
    ((kind,),) = read_state(
        settings,
        "SELECT tool_name FROM operations WHERE approval_request_id = :id",
        id=approval_id,
    )
    return kind


@pytest.mark.named_runs
def test_a_renamed_tool_keeps_its_approvals_and_its_report(tmp_path: Path) -> None:
    """Proposes a creation and has an operator approve it while Linear cannot be called, then
    publishes the creation tool under another name, restarts the gateway, and retries the approval
    through the new name.

    Checks the catalog and the escalation prompt name only the new tool, the gateway carries the
    stored approval out as a creation, the retry gets its result, and the report counts the
    proposal and the approval from before the rename with the issue created after it. The kind's
    name, under which operations are stored and events named, did not follow the tool's.
    """
    settings = gateway_settings(tmp_path)
    since = datetime.now(UTC)
    arguments = proposal_payload(run_id="run-renamed")
    with agent_client(settings) as before:
        approval_id = call_tool(before, "create_linear_issue", arguments)["approval_request_id"]
        with patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()):
            decide(before, approval_id)
        assert stored(before, approval_id).state.value == "approved"

    with (
        patch.object(creation_tool, "CREATE_LINEAR_ISSUE", "file_linear_issue"),
        agent_client(settings) as after,
    ):
        names = [tool["name"] for tool in rpc(after, "tools/list", {})["tools"]]
        prompt = rpc(
            after, "prompts/get", {"name": "incident_escalation", "arguments": {"incident": "X"}}
        )
        wait_for_state(after, approval_id, "completed")
        retried = call_tool(
            after,
            "file_linear_issue",
            {**arguments, "approval": {"approval_request_id": approval_id}},
        )
        summary = service_of(after).decisions.decision_summary(
            since=since, kind="create_linear_issue"
        )

    assert "file_linear_issue" in names and "create_linear_issue" not in names
    told = prompt["messages"][0]["content"]["text"]
    assert told.count("file_linear_issue") == 2 and "create_linear_issue" not in told
    assert retried["status"] == "ok" and retried["idempotent_replay"] is True
    assert _stored_kind(settings, approval_id) == "create_linear_issue"
    assert (summary.proposals, summary.approved, summary.carried_out) == (1, 1, 1)


def test_every_kind_the_gateway_carries_out_has_its_operator_pages(client: TestClient) -> None:
    """Reads the kinds of operation the gateway carries out.

    Checks the operator's pages have each kind's own, by its name.
    """
    names = [execution.kind.name for execution in service_of(client).executions]

    assert names == ["create_linear_issue"]
    assert all(isinstance(operator_kinds.KIND_PAGES.named(name), CreationPages) for name in names)


class _MarkedPages(CreationPages):
    """The creation's operator pages with each part marked, to show where a page took it from."""

    title = "Marked kind"
    carried_out_label = "Marked carried out"
    approve_label = "Marked approval"

    def listed(self, request: Mapping[str, Any]) -> str:
        return "Marked listed"

    def details(self, proposal: StoredOperation, request: Mapping[str, Any]) -> str:
        return "<p>Marked details</p>"

    def made(self, made: LinearIssue) -> str:
        return f"<p>Marked made {made.issue_id}</p>"

    def settled(self, result: ReconciliationOutcome) -> str:
        return f"<p>Marked settled {result.issue_id}</p>"

    def settling(self, form: views.FormFor) -> str:
        return "<p>Marked settling</p>" + form("reconcile", "<button>Settle</button>")


@pytest.mark.named_runs
def test_each_page_shows_what_is_the_kinds_own_as_its_pages_do(tmp_path: Path) -> None:
    """Gives the creation marked operator pages, after another kind's. Then proposes three
    creations: approves the first from its page, leaves the second approved and not carried out,
    and the third with an unknown outcome, which it settles.

    Checks each page takes what is the kind's own from the kind's pages: a proposal's details and
    approval button, what an approval made, what the lists call an operation, the report's names,
    the ways to settle an operation, and what settling led to.
    """
    marked = ByKind({ANOTHER_KIND: _FilingTicketsPages(), "create_linear_issue": _MarkedPages()})
    with (
        patch.object(operator_kinds, "KIND_PAGES", marked),
        agent_client(gateway_settings(tmp_path)) as client,
    ):
        created = propose(client, run_id="run-created")
        waiting = propose(client, run_id="run-waiting")
        unknown = propose(client, run_id="run-unknown")
        approved = decide(client, created).text
        proposal = client.get(f"/operator/proposals/{unknown}").text
        approve_without_executing(tmp_path, waiting)
        queue = client.get("/operator").text
        summary = client.get("/operator/summary").text
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            operator_approve(client, unknown)
        settling = client.get(f"/operator/proposals/{unknown}").text
        operation = stored(client, unknown)
        ours = AdapterIssue(
            issue_id="MOCK-9",
            title=proposal_payload()["title"],
            priority=1,
            uuid=operation.target_id,
            url="https://linear.app/example/issue/MOCK-9",
            team_id=TEAM_ID,
            description=operation_description(
                proposal_payload()["description"], operation.idempotency_key
            ),
        )
        with patch.object(MockLinearAdapter, "get_issue", return_value=ours):
            settled = reconcile(client, unknown, issue_id="MOCK-9")

    assert "<p>Marked details</p>" in proposal and ">Marked approval</button>" in proposal
    assert "<p>Marked made " in approved
    assert _listed_as(queue, waiting) == "Marked listed"
    assert "<h2>Marked kind</h2>" in summary and "<th>Marked carried out</th>" in summary
    assert "<p>Marked settling</p>" in settling
    assert settled.status_code == 200 and "<p>Marked settled MOCK-9</p>" in settled.text


# What each action's page shows once it is recorded, and the state it leaves the operation in.
_LED_TO = {
    "approve": ("<p>State: <strong>completed</strong></p>", "completed"),
    "reject": ("<p>State: <strong>rejected</strong></p>", "rejected"),
    "reconcile": ("<p>The operation created MOCK-9, and is closed.</p>", "completed"),
    "close": ("<p>State: <strong>closed</strong></p>", "closed"),
}


@pytest.mark.named_runs
@pytest.mark.parametrize("action", list(_LED_TO))
def test_what_an_action_led_to_is_shown_without_reading_the_operation_once_it_is_recorded(
    client: TestClient, tmp_path: Path, action: str
) -> None:
    """Approves or rejects a proposal from its page, or loses Linear's answer to an approved one,
    claimed long enough ago, and settles it against its issue or closes it. Reading an operation
    fails once the action has returned what it led to.

    Checks the page shows what the action led to, and the operation is left so. A page that read
    the operation once the action was recorded would report a failure for a decision that stands,
    and refuse its retry.
    """
    approval_id = propose(client)
    if action in ("reconcile", "close"):
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            decide(client, approval_id)
        change_state(
            gateway_settings(tmp_path),
            "UPDATE operations SET used_at = '2026-01-01T00:00:00+00:00'",
        )
    operation = stored(client, approval_id)
    ours = AdapterIssue(
        issue_id="MOCK-9",
        title=proposal_payload()["title"],
        priority=1,
        uuid=operation.target_id,
        url="https://linear.app/example/issue/MOCK-9",
        team_id=TEAM_ID,
        description=operation_description(
            proposal_payload()["description"], operation.idempotency_key
        ),
    )
    recorded: list[str] = []
    read = ProxyStore.get_proposal
    act = getattr(OperatorActions, action)

    def read_until_recorded(self: Any, approval_request_id: str) -> StoredOperation | None:
        if recorded:
            raise RuntimeError("the operation was read once the action on it was recorded")
        return read(self, approval_request_id)

    async def act_and_note(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await act(self, *args, **kwargs)
        recorded.append(action)
        return result

    with (
        patch.object(ProxyStore, "get_proposal", read_until_recorded),
        patch.object(OperatorActions, action, act_and_note),
        patch.object(
            MockLinearAdapter, "get_issue", linear_holding(*([ours] if action != "close" else []))
        ),
    ):
        if action == "reconcile":
            page = reconcile(client, approval_id, issue_id="MOCK-9")
        elif action == "close":
            page = close(client, approval_id)
        else:
            page = decide(client, approval_id, reject=action == "reject")

    shows, state = _LED_TO[action]
    assert recorded == [action]
    assert page.status_code == 200 and shows in page.text, page.text
    assert stored(client, approval_id).state.value == state


# The state a rejection or a closing leaves an operation in, and what its page shows of it.
_DECIDED = {
    "reject": ("rejected", "<p>State: <strong>rejected</strong></p>"),
    "close": ("closed", "<p>State: <strong>closed</strong></p>"),
}


@pytest.mark.named_runs
@pytest.mark.parametrize("action", list(_DECIDED))
def test_a_rejection_or_a_closing_is_shown_as_its_own_transaction_left_it(
    client: TestClient, tmp_path: Path, action: str
) -> None:
    """Rejects a proposal from its page, or loses Linear's answer to an approved one, claimed long
    enough ago, and closes it. Reading the operation from the store fails once it is rejected or
    closed.

    Checks the page shows the state the action left, and the operation is left so. The action
    reads what it led to inside the transaction that records it: a read after the commit could
    report a failure for a decision that stands, and its retry would be refused.
    """
    approval_id = propose(client)
    if action == "close":
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            decide(client, approval_id)
        change_state(
            gateway_settings(tmp_path),
            "UPDATE operations SET used_at = '2026-01-01T00:00:00+00:00'",
        )
    state, shows = _DECIDED[action]
    read = ProxyStore.get_proposal

    def read_until_decided(self: Any, approval_request_id: str) -> StoredOperation | None:
        operation = read(self, approval_request_id)
        if operation is not None and operation.state.value == state:
            raise RuntimeError("the operation was read after the transaction that decided it")
        return operation

    with (
        patch.object(ProxyStore, "get_proposal", read_until_decided),
        patch.object(MockLinearAdapter, "get_issue", linear_holding()),
    ):
        if action == "close":
            page = close(client, approval_id)
        else:
            page = decide(client, approval_id, reject=True)

    assert page.status_code == 200 and shows in page.text, page.text
    assert stored(client, approval_id).state.value == state


# The refusal each action gives an id no operation has.
_NO_OPERATION = {
    "approve": "<p>Unknown proposal</p>",
    "reject": "<p>Unknown proposal</p>",
    "reconcile": "<p>Only executing or unknown operations can be reconciled</p>",
    "close": "<p>Only executing or unknown operations can be closed</p>",
}


@pytest.mark.parametrize("action", list(_NO_OPERATION))
def test_an_action_on_an_id_no_operation_has_is_refused_as_that_action_refuses_it(
    client: TestClient, action: str
) -> None:
    """Approves, rejects, reconciles and closes, from the operator's pages, an id no operation has.

    Checks each is refused with that action's own reason.
    """
    missing = "00000000-0000-4000-8000-000000000999"
    if action == "reconcile":
        page = reconcile(client, missing)
    elif action == "close":
        page = close(client, missing)
    else:
        page = decide(client, missing, reject=action == "reject")

    assert page.status_code == 409 and _NO_OPERATION[action] in page.text, page.text


@pytest.mark.named_runs
def test_the_operations_to_settle_are_listed_as_sent_to_the_services_their_kinds_reach(
    tmp_path: Path,
) -> None:
    """Names the creation's service Tracker, then leaves a creation with an unknown outcome.

    Checks the operators' list of operations to settle says they were sent to Tracker, the
    service as its kind names it.
    """
    with (
        patch.object(CreateLinearIssue, "integration_name", "Tracker"),
        agent_client(gateway_settings(tmp_path)) as client,
    ):
        unknown = propose(client)
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            operator_approve(client, unknown)
        queue = client.get("/operator").text

    assert "<h2>Operations to settle</h2>" in queue and "<th>Sent to Tracker</th>" in queue
