"""Carrying out an approved operation once, and settling an outcome nobody saw.

What the gateway tries again by itself is in `test_approval_retry.py`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from proxy.core.decisions import ApprovalDecision
from proxy.core.errors import (
    IN_FLIGHT_DETAIL,
    NoLongerAccepted,
    OperationConflict,
    OperationInFlight,
)
from proxy.core.kinds import ApprovalPayload
from proxy.core.operation import identify
from proxy.core.service import ProxyService
from proxy.core.settlement import ClosingDecision, ReconciliationDecision
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.errors import LinearRateLimited
from proxy.integrations.linear.linear import LinearGraphQLAdapter
from proxy.integrations.linear.models import LINEAR_PRIORITY, AdapterIssue
from proxy.integrations.linear.operation_identity import operation_description
from proxy.operations.create_linear_issue.kind import operation_payload
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import StoreTransaction
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    AGENT_ID,
    ANOTHER_TEAM,
    INTEGRATIONS,
    OPERATOR_ID,
    PUBLIC_BASE_URL,
    TEAM_ID,
    approve_in_store,
    approve_without_executing,
    as_agent,
    call_tool,
    change_state,
    close,
    commit,
    create_issue,
    decide,
    for_source,
    gateway_service,
    gateway_settings,
    gateway_store,
    integration_named,
    linear_holding,
    linear_settings,
    naming,
    operator_approve,
    outcome,
    proposal_payload,
    propose,
    read_state,
    reconcile,
    replica_clock_ahead,
    service_of,
    shown,
    stored,
)
from support.simulated_linear import SimulatedLinear

ANOTHER_ISSUE = "00000000-0000-4000-8000-000000000124"


@pytest.mark.named_runs
def test_an_approval_is_carried_out_at_once_and_answers_with_the_issue(client: TestClient) -> None:
    """Approves a proposal and reads the answer to the approval itself.

    Checks the answer is `completed` with the issue, that the gateway recorded the execution as
    its own, that the adapter ran once, and that the agent's later retry replays the issue.
    """
    approval_id = propose(client)
    with patch.object(
        MockLinearAdapter, "create_issue", autospec=True, side_effect=MockLinearAdapter.create_issue
    ) as create:
        answer = decide(client, approval_id)
        retry = create_issue(client, approval_id)

    assert outcome(answer) == "completed"
    assert retry["issue"]["issue_id"] in answer.text
    assert retry["idempotent_replay"] is True
    assert create.call_count == 1
    executed = next(
        event
        for event in client.get("/trace/run-safety").json()["events"]
        if event["event_type"] == "tool.create_linear_issue.executed"
    )
    assert executed["details"]["executed_by"] == "gateway"


@pytest.mark.named_runs
def test_durable_claim_prevents_concurrent_and_uncertain_reexecution(tmp_path, caplog):
    """Exercises the service directly with a controllable adapter, in two parts.

    First, holds one approved creation inside the adapter and checks a concurrent second call is
    refused as already executing; the adapter runs once and a later call is a replay. Second, makes
    the adapter time out and checks the operation is left `unknown`, that the log names the kind
    of failure without quoting it, and that neither this service nor a freshly constructed one
    over the same database calls the adapter again.
    """
    settings = gateway_settings(tmp_path)
    entered, release = Event(), Event()
    adapter = Mock(name="adapter")
    adapter.name = "MOCK"

    def create(**kwargs):
        entered.set()
        assert release.wait(5)
        return AdapterIssue(issue_id="TEST-1", title=kwargs["title"], priority=1)

    adapter.create_issue.side_effect = create
    service = gateway_service(settings, adapter=adapter)
    store = service.store
    caller = CallerIdentity(user_id=AGENT_ID)
    request = CreateLinearIssueRequest(**proposal_payload())
    challenge = service.proposals.answer(request=request, caller=caller)
    approve_in_store(store, challenge.approval_request_id)
    request = request.model_copy(
        update={"approval": ApprovalPayload(approval_request_id=challenge.approval_request_id)}
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.proposals.answer, request=request, caller=caller)
        try:
            assert entered.wait(5)
            with pytest.raises(OperationInFlight, match="executing"):
                service.proposals.answer(request=request, caller=caller)
        finally:
            release.set()
        assert first.result().status == "ok"
    assert adapter.create_issue.call_count == 1
    assert service.proposals.answer(request=request, caller=caller).idempotent_replay

    # A different request, so the proxy derives a different key and this is a second operation.
    request = CreateLinearIssueRequest(**proposal_payload(title="Safety test issue that times out"))
    challenge = service.proposals.answer(request=request, caller=caller)
    approve_in_store(store, challenge.approval_request_id)
    request = request.model_copy(
        update={"approval": ApprovalPayload(approval_request_id=challenge.approval_request_id)}
    )
    adapter.create_issue.side_effect = TimeoutError("lost response")
    with (
        caplog.at_level(logging.ERROR, logger="proxy.core.execution"),
        pytest.raises(OperationConflict, match="unknown"),
    ):
        service.proposals.answer(request=request, caller=caller)
    # The audit event says the outcome is unknown; the log is the only place naming the kind of
    # failure. The adapter's own words stay out of it, the same rule the redaction test enforces.
    assert "TimeoutError" in caplog.text
    assert "lost response" not in caplog.text
    restarted = gateway_service(settings, adapter=adapter)
    with pytest.raises(OperationInFlight, match="unknown"):
        restarted.proposals.answer(request=request, caller=caller)
    assert adapter.create_issue.call_count == 2
    timed_out = identify(
        operation_payload(request, settings.linear.team_id),
        caller_id=caller.user_id,
        kind_name=None,
    )
    assert store.get_operation(timed_out.key).state == "unknown"


def test_operation_transitions_have_only_one_winner(tmp_path):
    """Drives the store's operation state machine directly.

    An unapproved proposal can be neither claimed nor completed. Once approved, two concurrent
    claims yield exactly one success, as do two concurrent completions. Marking the completed
    operation `unknown` afterwards leaves it completed with its response intact.
    """
    store = gateway_store(gateway_settings(tmp_path))
    claim = {
        "idempotency_key": "test-operation",
        "approval_request_id": "test-approval",
        "caller_id": "agent",
        "request_hash": "a" * 64,
    }
    commit(
        store,
        "reserve_proposal",
        **claim,
        request_payload=proposal_payload(),
        lifetime=timedelta(minutes=10),
        tool_name="create_linear_issue",
        target_id=ANOTHER_ISSUE,
    )
    assert not commit(store, "claim_execution", **claim)
    completion = {"idempotency_key": "test-operation", "response_payload": {"status": "ok"}}
    assert not commit(store, "complete_operation", **completion)
    assert commit(
        store,
        "approve_proposal",
        approval_request_id="test-approval",
        request_hash="a" * 64,
        approver_id=OPERATOR_ID,
        justification="Reviewed",
    )
    for statement, arguments in (("claim_execution", claim), ("complete_operation", completion)):
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(commit, store, statement, **arguments) for _ in range(2)]
            assert sorted(attempt.result() for attempt in attempts) == [False, True]
    commit(store, "mark_unknown", "test-operation")
    operation = store.get_operation("test-operation")
    assert operation.state == "completed"
    assert operation.response == {"status": "ok"}


@pytest.mark.named_runs
def test_process_failure_after_external_success_never_reexecutes(client):
    """Lets the adapter create the issue but makes recording the completion fail with `OSError`.

    Checks the operator's approval reports the operation still executing, rather than failing,
    and that a retry reports it as unknown without calling the adapter again.
    """
    challenge = create_issue(client)
    with patch(
        "proxy.persistence.StoreTransaction.complete_operation",
        side_effect=OSError("disk unavailable"),
    ):
        answer = decide(client, challenge["approval_request_id"])
    assert answer.status_code == 200 and outcome(answer) == "executing"
    with patch.object(MockLinearAdapter, "create_issue") as create:
        create_issue(client, challenge["approval_request_id"], error="unknown")
        create.assert_not_called()


@pytest.mark.named_runs
def test_a_completion_never_commits_without_its_audit_event(client, monkeypatch) -> None:
    """Approves a proposal, fails the audit write that records its execution, and checks that the
    completion rolled back with it.

    The operation stays claimed: the operator sees it executing, the trail holds no execution
    event, and a retry is refused as in flight rather than replaying a result whose execution the
    trail never recorded. It is reconciled like any other unobserved outcome.
    """
    payload = proposal_payload()
    approval_id = propose(client)
    retry = {**payload, "approval": {"approval_request_id": approval_id}}

    append_event = StoreTransaction.append_event

    def failing_execution_record(self, **event):
        if event["event_type"] == "tool.create_linear_issue.executed":
            raise OSError("disk I/O error")
        return append_event(self, **event)

    monkeypatch.setattr(StoreTransaction, "append_event", failing_execution_record)
    answer = decide(client, approval_id)
    monkeypatch.setattr(StoreTransaction, "append_event", append_event)
    assert outcome(answer) == "executing"

    assert stored(client, approval_id).state.value == "executing"
    trail = client.get("/trace/run-safety").json()
    assert "tool.create_linear_issue.executed" not in [e["event_type"] for e in trail["events"]]
    call_tool(client, "create_linear_issue", retry, error=IN_FLIGHT_DETAIL)


@pytest.mark.named_runs
def test_a_lost_answer_at_approval_tells_the_operator_to_reconcile(client: TestClient) -> None:
    """Approves a proposal while Linear's answer is lost.

    Checks the approval's answer is `unknown` and points the operator at reconciliation, rather
    than failing the request whose decision was already recorded.
    """
    approval_id = propose(client)
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        response = decide(client, approval_id)

    assert response.status_code == 200
    assert outcome(response) == "unknown"
    assert "Reconcile it on its operator page" in response.text


@pytest.mark.named_runs
def test_mock_without_lookup_cannot_settle_an_unknown_operation(client: TestClient) -> None:
    """Distinguishes a backend with no lookup from one reporting a missing issue."""
    approval_id = propose(client)
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        assert outcome(decide(client, approval_id)) == "unknown"

    response = reconcile(client, approval_id)

    assert response.status_code == 409
    assert "does not support external reconciliation" in response.text
    assert stored(client, approval_id).state.value == "unknown"


@pytest.mark.named_runs
def test_operator_reconciles_only_matching_existing_issue(client):
    """Leaves an approved creation `unknown` via an adapter timeout, then reconciles it by hand.

    The agent cannot reach the page that reconciles. The operator is refused (409) when the named
    issue is not the one with this operation's id, and accepted (200) when it is. A retry then
    replays the reconciled issue without calling the adapter a second time.
    """
    payload = proposal_payload()
    approval_id = propose(client)
    # The operation key is derived by the proxy, and so is the id its issue is created under.
    operation = stored(client, approval_id)
    operation_key = operation.idempotency_key
    ours = AdapterIssue(
        issue_id="MOCK-123",
        title=payload["title"],
        priority=1,
        uuid=operation.target_id,
        url="https://linear.app/example/issue/MOCK-123",
        team_id=TEAM_ID,
        description=operation_description(payload["description"], operation_key),
    )

    def settle(found: AdapterIssue) -> int:
        with patch.object(MockLinearAdapter, "get_issue", return_value=found):
            return reconcile(client, approval_id, issue_id="MOCK-123").status_code

    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()) as create:
        operator_approve(client, approval_id)
        create_issue(client, approval_id, error="unknown")
        page = f"/operator/proposals/{approval_id}/reconcile"
        agent = TestClient(client.app, base_url=PUBLIC_BASE_URL, headers=as_agent())
        assert agent.post(page, data={"csrf": "x"}, follow_redirects=False).status_code == 303
        another = replace(ours, uuid=ANOTHER_ISSUE, description="different request")
        assert settle(another) == 409
        assert settle(ours) == 200
        replay = create_issue(client, approval_id)

    assert replay["idempotent_replay"] and replay["issue"]["issue_id"] == "MOCK-123"
    assert create.call_count == 1


@pytest.mark.named_runs
def test_reconciliation_asks_linear_while_a_hold_keeps_agents_from_it(client: TestClient) -> None:
    """Leaves a creation `unknown`, holds Linear on a rate limit, and has the operator reconcile
    while Linear refuses the lookup, then while it finds the issue.

    Checks each attempt asks Linear despite the hold, the refusal leaves the operation blocked and
    the hold as it was, and the issue found settles the operation.
    """
    payload = proposal_payload()
    approval_id = propose(client)
    operation = stored(client, approval_id)
    ours = AdapterIssue(
        issue_id="MOCK-123",
        title=payload["title"],
        priority=1,
        uuid=operation.target_id,
        url="https://linear.app/example/issue/MOCK-123",
        team_id=TEAM_ID,
        description=operation_description(payload["description"], operation.idempotency_key),
    )
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        operator_approve(client, approval_id)
        create_issue(client, approval_id, error="unknown")
    service = service_of(client)
    service.store.hold("linear", "rate_limited", seconds=300)
    held = service.store.backoff("linear")

    refused = LinearRateLimited(retry_after=600)
    with patch.object(MockLinearAdapter, "get_issue", side_effect=refused) as lookup:
        assert reconcile(client, approval_id, issue_id="MOCK-123").status_code == 409
    assert lookup.call_count == 1
    assert service.store.backoff("linear") == held
    assert service.decisions.approval_status(approval_id).status == "unknown"

    with patch.object(MockLinearAdapter, "get_issue", return_value=ours) as lookup:
        assert reconcile(client, approval_id, issue_id="MOCK-123").status_code == 200
    assert lookup.call_count == 1
    assert service.decisions.approval_status(approval_id).status == "completed"


@pytest.mark.named_runs
def test_an_edited_issue_still_settles_the_operation_that_created_it(client: TestClient) -> None:
    """Loses Linear's answer, has somebody change the issue's title, priority and description, and
    reconciles.

    Checks the issue is recognised by the id the gateway gave it, and that the operator is shown
    what changed and the audit trail records it.
    """
    approval_id = propose(client)
    edited = AdapterIssue(
        issue_id="MOCK-123",
        title="Checkout: errors since 4.2.0",
        priority=3,
        uuid=stored(client, approval_id).target_id,
        url="https://linear.app/example/issue/MOCK-123",
        description="Rewritten in full",
        team_id=TEAM_ID,
    )

    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        operator_approve(client, approval_id)
    with patch.object(MockLinearAdapter, "get_issue", return_value=edited):
        settled = reconcile(client, approval_id)

    assert settled.status_code == 200
    for difference in (
        "title: approved 'Safety test issue', now 'Checkout: errors since 4.2.0'",
        "priority: approved urgent, now medium",
        "description: changed since it was approved",
    ):
        assert f"<li>{difference}</li>" in shown(settled)
    recorded = client.get("/trace/run-safety").json()["events"][-1]
    assert recorded["event_type"] == "tool.create_linear_issue.reconciled"
    assert "priority: approved urgent, now medium" in recorded["details"]["differences"]


def _operation_with_a_lost_answer(client: TestClient) -> tuple[str, AdapterIssue, AdapterIssue]:
    """An operation left `unknown`, the issue it created, and a copy somebody made of that issue."""
    approval_id = propose(client)
    operation = stored(client, approval_id)
    key = operation.idempotency_key
    payload = proposal_payload()
    original = AdapterIssue(
        issue_id="MOCK-123",
        title=payload["title"],
        priority=LINEAR_PRIORITY[payload["priority"]],
        uuid=operation.target_id,
        url="https://linear.app/example/issue/MOCK-123",
        description=operation_description(payload["description"], key),
        team_id=TEAM_ID,
    )
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        operator_approve(client, approval_id)
    return approval_id, original, replace(original, issue_id="MOCK-124", uuid=ANOTHER_ISSUE)


@pytest.mark.named_runs
def test_an_issue_moved_to_another_team_does_not_settle_an_operation(client: TestClient) -> None:
    """Shows Linear the operation's issue, with the id the gateway gave it, after it was moved to
    another team.

    Checks it is refused and the operation stays `unknown`: the gateway serves its own team only.
    """
    approval_id, original, _copy = _operation_with_a_lost_answer(client)
    moved = replace(original, team_id=ANOTHER_TEAM)
    with patch.object(MockLinearAdapter, "get_issue", linear_holding(moved)):
        refused = reconcile(client, approval_id)
    assert refused.status_code == 409 and "can have been copied" in refused.text
    assert stored(client, approval_id).state.value == "unknown"


@pytest.mark.parametrize("original_exists", [True, False])
@pytest.mark.named_runs
def test_a_copy_never_settles_an_operation(client: TestClient, original_exists: bool) -> None:
    """Names a copy of the operation's issue, with the operation's line in its description, whether
    or not Linear shows the original.

    Checks it is refused, because everything but the id can be copied. The original, when there is
    one, then settles the operation without being named.
    """
    approval_id, original, copy = _operation_with_a_lost_answer(client)
    issues = (original, copy) if original_exists else (copy,)
    with patch.object(MockLinearAdapter, "get_issue", linear_holding(*issues)):
        refused = reconcile(client, approval_id, issue_id="MOCK-124")
        assert refused.status_code == 409 and "can have been copied" in refused.text
        assert stored(client, approval_id).state.value == "unknown"
        settled = reconcile(client, approval_id)
    if original_exists:
        assert "The operation created MOCK-123, and is closed." in settled.text
    else:
        assert settled.status_code == 409 and "has no issue" in settled.text


def _sent_long_ago(tmp_path: Path, approval_id: str) -> None:
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET used_at = '2026-01-01T00:00:00+00:00' "
        "WHERE approval_request_id = :approval_id",
        approval_id=approval_id,
    )


def _close(client: TestClient, approval_id: str, why: str = "Looked in every team, none") -> Any:
    return close(client, approval_id, justification=why)


@pytest.mark.named_runs
def test_an_operation_with_no_issue_to_find_is_closed_by_the_operator(
    client: TestClient, tmp_path: Path
) -> None:
    """Loses Linear's answer to a creation for a source case, finds no issue, and closes it.

    Checks the request never executes after that, the agent is told who ended it and why, the audit
    trail has the decision, and the source case is free for a new proposal, which needs a new
    decision.
    """
    first = for_source("run-safety", "Checkout fails")
    approval_id = call_tool(client, "create_linear_issue", first)["approval_request_id"]
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        operator_approve(client, approval_id)
    _sent_long_ago(tmp_path, approval_id)

    with (
        patch.object(MockLinearAdapter, "get_issue", linear_holding()),
        patch.object(MockLinearAdapter, "create_issue") as create,
    ):
        closed = _close(client, approval_id)
        retry = call_tool(client, "create_linear_issue", first)
        again = call_tool(
            client, "create_linear_issue", for_source("run-next", "Checkout still fails")
        )
    create.assert_not_called()
    assert outcome(closed) == "closed"
    assert retry["status"] == "rejected" and retry["justification"] == "Looked in every team, none"
    assert "without a confirmed issue" in retry["message"]
    assert again["status"] == "input_required"
    event = client.get("/trace/run-safety").json()["events"][-1]
    assert event["event_type"] == "tool.create_linear_issue.closed"
    assert event["details"]["approver_id"] == OPERATOR_ID and event["details"]["was"] == "unknown"
    assert _close(client, approval_id).status_code == 409


@pytest.mark.named_runs
def test_an_operation_is_not_closed_while_it_may_still_be_settled(
    client: TestClient, tmp_path: Path
) -> None:
    """Closes an operation right after it was sent, then, once no answer can come, while Linear has
    its issue and while the lookup fails.

    Checks each is refused with its own reason, the issue is shown, and the operation stays open.
    """
    approval_id, original, _ = _operation_with_a_lost_answer(client)
    with patch.object(MockLinearAdapter, "get_issue", linear_holding()):
        too_soon = _close(client, approval_id)
    _sent_long_ago(tmp_path, approval_id)
    with patch.object(MockLinearAdapter, "get_issue", linear_holding(original)):
        there = _close(client, approval_id)
    with patch.object(MockLinearAdapter, "get_issue", side_effect=TimeoutError()):
        unverified = _close(client, approval_id)

    assert [answer.status_code for answer in (too_soon, there, unverified)] == [409] * 3
    assert "five minutes" in too_soon.text
    assert "MOCK-123 (https://linear.app/example/issue/MOCK-123)" in there.text
    assert "Could not verify" in unverified.text
    assert stored(client, approval_id).state.value == "unknown"
    undecided = propose(client, run_id="run-undecided")
    assert _close(client, undecided).status_code == 409


@pytest.mark.named_runs
def test_a_claim_is_dated_by_the_databases_clock(client: TestClient, tmp_path: Path) -> None:
    """Has a replica whose clock is ten minutes ahead of the database's claim an operation and lose
    Linear's answer.

    Checks the time the operation was claimed at is the database's, not the replica's.
    """
    approval_id = propose(client)
    with (
        replica_clock_ahead(10, "proxy.persistence.transaction"),
        patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()),
    ):
        operator_approve(client, approval_id)
    (claimed,) = read_state(
        gateway_settings(tmp_path),
        "SELECT EXTRACT(EPOCH FROM used_at - now())::float8 FROM operations "
        "WHERE approval_request_id = :approval_id",
        approval_id=approval_id,
    )
    assert claimed[0] < 60


@pytest.mark.parametrize(
    ("minutes_off", "claimed_minutes_ago", "closed"), [(10, 1, False), (-10, 6, True)]
)
@pytest.mark.named_runs
def test_the_five_minutes_before_a_close_are_the_databases_not_a_replicas(
    client: TestClient, tmp_path: Path, minutes_off: int, claimed_minutes_ago: int, closed: bool
) -> None:
    """Has an operator close an operation claimed a minute ago through a replica whose clock is ten
    minutes ahead of the database's, and one claimed six minutes ago through a replica whose clock
    is ten minutes behind.

    Checks the first is refused as too soon, and the second is closed.
    """
    approval_id, _, _ = _operation_with_a_lost_answer(client)
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET used_at = now() - make_interval(mins => :minutes) "
        "WHERE approval_request_id = :approval_id",
        minutes=claimed_minutes_ago,
        approval_id=approval_id,
    )
    with (
        replica_clock_ahead(minutes_off, "proxy.core.settlement", "proxy.persistence.transaction"),
        patch.object(MockLinearAdapter, "get_issue", linear_holding()),
    ):
        answer = _close(client, approval_id)
    if closed:
        assert outcome(answer) == "closed"
    else:
        assert answer.status_code == 409 and "five minutes" in answer.text
    assert (stored(client, approval_id).state.value == "closed") is closed


@pytest.mark.parametrize("integration", INTEGRATIONS)
@pytest.mark.parametrize("reaches_linear_first", ["next_operation", "paused_request"])
@pytest.mark.named_runs
def test_a_request_sent_after_closing_never_makes_a_second_issue_for_its_case(
    tmp_path: Path, reaches_linear_first: str, integration: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Pauses a replica after it claimed an operation and before its request left, for longer than
    five minutes. Meanwhile the operator closes the operation, since Linear has no issue, and the
    case's next alert is proposed and approved. The paused request then reaches Linear, after the
    next operation's or before it.

    Checks Linear was sent both creations and holds one issue, the case's next operation ends with
    it, the closed operation stays closed, and its trail and log record the request sent after
    closing, the log naming the operation's integration.
    """
    linear = SimulatedLinear(prefix="OPS")
    service = gateway_service(gateway_settings(tmp_path), adapter=linear.adapter(TEAM_ID))
    caller = CallerIdentity(user_id=AGENT_ID)

    def approved(run_id: str, title: str) -> str:
        request = CreateLinearIssueRequest(**for_source(run_id, title))
        proposed = service.proposals.answer(request=request, caller=caller)
        approve_in_store(service.store, proposed.approval_request_id)
        return proposed.approval_request_id

    paused_id = approved("run-paused", "Checkout fails")
    next_ids: list[str] = []
    send = LinearGraphQLAdapter.create_issue

    def paused_first(adapter: LinearGraphQLAdapter, **fields: Any) -> AdapterIssue:
        if not next_ids:
            _sent_long_ago(tmp_path, paused_id)
            service.settlement.close(
                approval_request_id=paused_id,
                decision=ClosingDecision(justification="Linear has nothing"),
                approver_id=OPERATOR_ID,
            )
            next_ids.append(approved("run-next", "Checkout still fails"))
            if reaches_linear_first == "next_operation":
                service.execution.resume(next_ids[0])
        return send(adapter, **fields)

    with (
        caplog.at_level(logging.ERROR, logger="proxy.core.execution"),
        integration_named(integration),
        patch.object(LinearGraphQLAdapter, "create_issue", paused_first),
    ):
        service.execution.resume(paused_id)
        if reaches_linear_first == "paused_request":
            service.execution.resume(next_ids[0])
            assert service.decisions.inspect_approval(next_ids[0]).state.value == "unknown"
            service.settlement.reconcile(
                approval_request_id=next_ids[0],
                decision=ReconciliationDecision(),
                approver_id=OPERATOR_ID,
            )

    closed, answered = (service.decisions.inspect_approval(i) for i in (paused_id, *next_ids))
    assert linear.creations == 2 and len(linear.issues) == 1
    assert closed.state.value == "closed" and answered.state.value == "completed"
    assert closed.target_id == answered.target_id == linear.issues[0]["id"]
    assert answered.response["issue"]["issue_id"] == linear.issues[0]["identifier"]
    late = service.store.list_events_for_run("run-paused")[-1]
    assert late["event_type"] == "tool.create_linear_issue.sent_after_closing"
    if reaches_linear_first == "paused_request":
        assert late["details"]["issue_id"] == linear.issues[0]["identifier"]
    else:
        assert late["details"]["outcome"] == "unknown"
    reached = late["details"].get("issue_id", "unknown")
    assert (
        f"A request reached {integration} after an operator closed its operation "
        f"approval_request_id={paused_id} issue_id={reached}"
    ) in caplog.messages


@pytest.mark.named_runs
def test_the_page_says_why_it_cannot_settle_and_closes(client: TestClient, tmp_path: Path) -> None:
    """Reconciles, on its page, an operation Linear has no issue for, then closes it there.

    Checks the first is refused with the gateway's reason, and the second ends the operation with
    the operator's justification.
    """
    approval_id, _, _ = _operation_with_a_lost_answer(client)
    _sent_long_ago(tmp_path, approval_id)
    with patch.object(MockLinearAdapter, "get_issue", linear_holding()):
        refused = reconcile(client, approval_id)
        closed = close(client, approval_id, justification="Looked in every team")
    assert refused.status_code == 409 and "Linear has no issue" in refused.text
    assert outcome(closed) == "closed"


@pytest.mark.named_runs
def test_a_call_that_fails_after_its_operation_was_settled_changes_nothing(
    tmp_path: Path,
) -> None:
    """Has the operator reconcile an operation while the call that created its issue still waits for
    Linear's answer, which then never comes.

    Checks the operation stays completed, the caller is told it changed, and the audit trail ends
    with the reconciliation instead of calling a settled outcome unknown.
    """
    service = gateway_service(gateway_settings(tmp_path))
    request = CreateLinearIssueRequest(**proposal_payload())
    caller = CallerIdentity(user_id=AGENT_ID)
    proposed = service.proposals.answer(request=request, caller=caller)
    approval_id = proposed.approval_request_id
    approve_in_store(service.store, approval_id)

    def settled_meanwhile(_adapter: MockLinearAdapter, **fields: Any) -> AdapterIssue:
        issue = AdapterIssue(
            issue_id="MOCK-123",
            title=fields["title"],
            priority=fields["priority"],
            uuid=fields["issue_id"],
            description=operation_description(fields["description"], fields["idempotency_key"]),
            team_id=TEAM_ID,
        )
        with patch.object(MockLinearAdapter, "get_issue", return_value=issue):
            service.settlement.reconcile(
                approval_request_id=approval_id,
                decision=ReconciliationDecision(),
                approver_id=OPERATOR_ID,
            )
        raise TimeoutError("lost response")

    retry = request.model_copy(
        update={"approval": ApprovalPayload(approval_request_id=approval_id)}
    )
    with (
        patch.object(MockLinearAdapter, "create_issue", settled_meanwhile),
        pytest.raises(OperationConflict, match="changed during execution"),
    ):
        service.proposals.answer(request=retry, caller=caller)

    assert service.decisions.approval_status(approval_id).status == "completed"
    events = [event["event_type"] for event in service.store.list_events_for_run("run-safety")]
    assert events[-1] == "tool.create_linear_issue.reconciled"
    assert "tool.create_linear_issue.unknown" not in events


@pytest.mark.named_runs
def test_a_lookalike_issue_does_not_settle_an_operation(client: TestClient) -> None:
    """Offers an issue with exactly the approved title, priority and description text, and neither
    the operation's id nor its line. Checks it is refused, whatever the operator says about it, and
    the operation stays blocked."""
    approval_id = propose(client)
    payload = proposal_payload()
    lookalike = AdapterIssue(
        issue_id="MOCK-124",
        title=payload["title"],
        priority=LINEAR_PRIORITY[payload["priority"]],
        uuid=ANOTHER_ISSUE,
        description=payload["description"],
        team_id=TEAM_ID,
    )
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        operator_approve(client, approval_id)
    with patch.object(MockLinearAdapter, "get_issue", return_value=lookalike):
        refused = reconcile(client, approval_id, issue_id="MOCK-124")
    assert refused.status_code == 409 and "does not match" in refused.text
    assert stored(client, approval_id).state.value == "unknown"


@pytest.mark.named_runs
def test_the_operator_reconciles_by_the_id_the_operation_gave_its_issue(
    client: TestClient,
) -> None:
    """Leaves an approved creation `unknown`, then reconciles it on its page without naming an
    issue.

    Checks the gateway looked the issue up by the id derived from the operation's key, closed the
    operation against it, and that the agent's retry then replays that issue rather than calling
    the adapter again.
    """
    payload = proposal_payload()
    approval_id = propose(client)
    operation_key = stored(client, approval_id).idempotency_key
    approved = {**payload, "approval": {"approval_request_id": approval_id}}
    looked_up: list[str] = []

    def existing(_adapter, issue_id: str) -> AdapterIssue:
        looked_up.append(issue_id)
        return AdapterIssue(
            issue_id="MOCK-777",
            title=payload["title"],
            priority=LINEAR_PRIORITY[payload["priority"]],
            uuid=issue_id,
            url="https://linear.app/example/issue/MOCK-777",
            team_id=TEAM_ID,
            description=operation_description(payload["description"], operation_key),
        )

    with (
        patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()) as create,
        patch.object(MockLinearAdapter, "get_issue", existing),
    ):
        operator_approve(client, approval_id)
        call_tool(client, "create_linear_issue", approved, error="unknown")
        assert reconcile(client, approval_id).status_code == 200
        replay = call_tool(client, "create_linear_issue", approved)

    assert looked_up == [stored(client, approval_id).target_id]
    assert replay["issue"]["issue_id"] == "MOCK-777" and replay["idempotent_replay"] is True
    assert create.call_count == 1


@pytest.mark.named_runs
@pytest.mark.parametrize("integration", INTEGRATIONS)
def test_an_operation_is_not_reconciled_by_a_gateway_for_another_team(
    tmp_path: Path, integration: str
) -> None:
    """Loses Linear's answer to a creation, then reconciles it through a gateway that has since been
    configured for another team.

    Checks it is refused, in full, before any issue is read: what that gateway's Linear holds says
    nothing about an approval given for another target.
    """
    service = gateway_service(gateway_settings(tmp_path))
    caller = CallerIdentity(user_id=AGENT_ID)
    request = CreateLinearIssueRequest(**proposal_payload())
    proposed = service.proposals.answer(request=request, caller=caller)
    approval_id = proposed.approval_request_id
    approve_in_store(service.store, approval_id)
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        service.execution.run_stored(approval_id)
    assert service.decisions.inspect_approval(approval_id).state.value == "unknown"

    moved = gateway_settings(tmp_path, linear=linear_settings(team_id=ANOTHER_TEAM))
    elsewhere = gateway_service(moved)
    with (
        integration_named(integration),
        patch.object(MockLinearAdapter, "get_issue") as read,
        pytest.raises(OperationConflict, match="Could not verify") as refused,
    ):
        elsewhere.settlement.reconcile(
            approval_request_id=approval_id,
            decision=ReconciliationDecision(),
            approver_id=OPERATOR_ID,
        )
    read.assert_not_called()
    assert str(refused.value) == naming(
        "Could not verify the existing Linear issue; operation remains blocked", integration
    )


@pytest.mark.named_runs
@pytest.mark.parametrize(
    ("field", "hidden"),
    [("title", "Checkout fails\u200bin EU"), ("description", "Update the READ\u200bME now")],
)
def test_an_approval_of_text_a_rule_now_refuses_is_not_carried_out(
    tmp_path: Path, field: str, hidden: str
) -> None:
    """Proposes a creation, stores a zero-width space in its title or description, as a gateway
    before the rule that refuses it stored it, and approves it without carrying it out, as a stop
    leaves an approval. Runs the gateway's pass over it, retries it as the agent with the request
    whose hash it still has, and withdraws it.

    Checks neither the pass nor the retry claims it or sends anything to Linear, the retry is told
    why, and the withdrawal is recorded.
    """
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    caller = CallerIdentity(user_id=AGENT_ID)
    request = CreateLinearIssueRequest(**proposal_payload())
    try:
        approval_id = service.proposals.answer(request=request, caller=caller).approval_request_id
        assert (
            change_state(
                settings,
                "UPDATE operations SET request = request || "
                "jsonb_build_object(CAST(:field AS text), CAST(:text AS text)) "
                "WHERE approval_request_id = :approval_id",
                field=field,
                text=hidden,
                approval_id=approval_id,
            )
            == 1
        )
        approve_in_store(service.store, approval_id)
        retry = request.model_copy(
            update={"approval": ApprovalPayload(approval_request_id=approval_id)}
        )

        with patch.object(MockLinearAdapter, "create_issue") as create:
            passed = service.execution.run_stored(approval_id)
            with pytest.raises(NoLongerAccepted, match="neither approved nor carried out"):
                service.proposals.answer(request=retry, caller=caller)
        left = service.decisions.inspect_approval(approval_id)
        withdrawn = service.decisions.reject(
            approval_request_id=approval_id,
            decision=ApprovalDecision(request_hash=left.request_hash, justification="Hidden text"),
            approver_id=OPERATOR_ID,
        )
    finally:
        service.store.close()

    create.assert_not_called()
    assert passed is None
    assert left.state.value == "approved" and left.used_at is None
    assert withdrawn.status == "rejected"


def _target_of(service: Any, approval_id: str) -> str:
    """The id the operation gave the issue it creates."""
    operation = service.store.get_proposal(approval_id)
    assert operation is not None and operation.target_id is not None
    return operation.target_id


def _an_issue_for(service: Any, approval_id: str, *, issue_id: str) -> AdapterIssue:
    """The issue Linear holds for this operation, exactly as it was approved."""
    operation = service.store.get_proposal(approval_id)
    assert operation is not None
    fields = operation.request
    return AdapterIssue(
        issue_id="MOCK-321",
        title=fields["title"],
        priority=fields["priority"],
        uuid=issue_id,
        url="https://linear.app/example/issue/MOCK-321",
        team_id=TEAM_ID,
        description=operation_description(fields["description"], operation.idempotency_key),
    )


@contextmanager
def _an_approved_creation(
    tmp_path: Path,
) -> Iterator[tuple[ProxyService, CreateLinearIssueRequest, str]]:
    """A gateway holding one approved creation nothing has carried out, with the agent's retry of
    it and its approval id; its store is closed afterwards, whatever the test did."""
    service = gateway_service(gateway_settings(tmp_path))
    try:
        request = CreateLinearIssueRequest(**proposal_payload())
        approval_id = service.proposals.answer(
            request=request, caller=CallerIdentity(user_id=AGENT_ID)
        ).approval_request_id
        approve_in_store(service.store, approval_id)
        retry = request.model_copy(
            update={"approval": ApprovalPayload(approval_request_id=approval_id)}
        )
        yield service, retry, approval_id
    finally:
        service.store.close()


@pytest.mark.named_runs
def test_a_completion_that_finds_its_operation_changed_says_so(tmp_path: Path) -> None:
    """Approves a creation and lets Linear create the issue, but has the operation no longer
    executing when the gateway records it.

    Checks the caller is told the operation changed during completion, and no execution is
    recorded.
    """
    caller = CallerIdentity(user_id=AGENT_ID)
    with _an_approved_creation(tmp_path) as (service, retry, _):
        with (
            patch.object(StoreTransaction, "complete_operation", return_value=False),
            pytest.raises(OperationConflict, match="changed during completion"),
        ):
            service.proposals.answer(request=retry, caller=caller)

        events = service.store.list_events_for_run("run-safety")
    assert "tool.create_linear_issue.executed" not in [event["event_type"] for event in events]


@pytest.mark.named_runs
def test_a_reconciliation_that_finds_its_operation_changed_says_so(tmp_path: Path) -> None:
    """Loses Linear's answer to an approved creation, then has the operation change while the
    operator reconciles it against the issue Linear holds.

    Checks the operator is told the operation changed during reconciliation, and no reconciliation
    is recorded.
    """
    caller = CallerIdentity(user_id=AGENT_ID)
    with _an_approved_creation(tmp_path) as (service, retry, approval_id):
        with (
            patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()),
            pytest.raises(OperationConflict, match="unknown"),
        ):
            service.proposals.answer(request=retry, caller=caller)
        issue = _an_issue_for(service, approval_id, issue_id=_target_of(service, approval_id))

        with (
            patch.object(MockLinearAdapter, "get_issue", return_value=issue),
            patch.object(StoreTransaction, "complete_operation", return_value=False),
            pytest.raises(OperationConflict, match="changed during reconciliation"),
        ):
            service.settlement.reconcile(
                approval_request_id=approval_id,
                decision=ReconciliationDecision(),
                approver_id=OPERATOR_ID,
            )

        events = service.store.list_events_for_run("run-safety")
    assert "tool.create_linear_issue.reconciled" not in [event["event_type"] for event in events]


_OPERATOR_SEES = {
    "completed": "Created in Linear.",
    "unknown": (
        "Linear's answer was lost or refused, so the operation is blocked. Reconcile it on its "
        "operator page."
    ),
    "closed": (
        "Closed by an operator without a confirmed issue; the gateway will not try it again. "
        "Whether Linear created one was never established. A new proposal for the same case needs "
        "a new decision, and Linear holds at most one issue for the case."
    ),
}
_NOT_CLOSED = {
    "too_soon": (
        "The operation was sent to Linear less than five minutes ago, and an answer may still "
        "come. Try again later."
    ),
    "unverified": (
        "Could not verify the existing Linear issue; operation remains blocked. It is closed only "
        "after looking"
    ),
    "there": (
        "Linear has the issue this operation created: MOCK-123 "
        "(https://linear.app/example/issue/MOCK-123). Reconcile the operation with it instead of "
        "closing it."
    ),
}
_NO_ISSUE_TO_RECONCILE = (
    "Linear has no issue under that id that the gateway can see; operation remains blocked. If you "
    "have made sure there is none, close the operation without an issue."
)
_AGENT_TOLD = {
    "closed": (
        "An operator closed this request without a confirmed issue, because what became of it in "
        "Linear was never established. Retrying it creates nothing. A changed request is a new "
        "proposal for an operator to decide."
    ),
    "unknown": "Execution outcome is unknown. Do not retry creation; reconcile with Linear.",
}


@pytest.mark.parametrize("integration", INTEGRATIONS)
@pytest.mark.named_runs
def test_the_operator_and_the_agent_are_told_in_full_what_became_of_an_operation(
    client: TestClient, tmp_path: Path, integration: str
) -> None:
    """Carries one proposal out, and loses Linear's answer to another. The operator then tries to
    close that one too soon, while the lookup fails and while Linear has its issue, reconciles it
    against no issue, and closes it; the agent repeats its call.

    Checks each answer says what became of the operation word for word, naming the operation's
    integration.
    """
    with integration_named(integration):
        completed = propose(client, run_id="run-completed", title="Checkout fails for every card")
        carried_out = decide(client, completed)
        approval_id, original, _ = _operation_with_a_lost_answer(client)
        lost = client.get(f"/operator/proposals/{approval_id}")
        with patch.object(MockLinearAdapter, "get_issue", linear_holding()):
            too_soon = _close(client, approval_id)
        _sent_long_ago(tmp_path, approval_id)
        with patch.object(MockLinearAdapter, "get_issue", side_effect=TimeoutError()):
            unverified = _close(client, approval_id)
        with patch.object(MockLinearAdapter, "get_issue", linear_holding(original)):
            there = _close(client, approval_id)
        with patch.object(MockLinearAdapter, "get_issue", linear_holding()):
            no_issue = reconcile(client, approval_id)
            closed = _close(client, approval_id)
        retry = create_issue(client)

    def named(text: str) -> str:
        return naming(text, integration)

    assert named(_OPERATOR_SEES["completed"]) in shown(carried_out)
    assert named(_OPERATOR_SEES["unknown"]) in shown(lost)
    assert named(_NOT_CLOSED["too_soon"]) in shown(too_soon)
    assert named(_NOT_CLOSED["unverified"]) in shown(unverified)
    assert named(_NOT_CLOSED["there"]) in shown(there)
    assert named(_NO_ISSUE_TO_RECONCILE) in shown(no_issue)
    assert named(_OPERATOR_SEES["closed"]) in shown(closed)
    assert retry["message"] == named(_AGENT_TOLD["closed"])


@pytest.mark.parametrize("integration", INTEGRATIONS)
@pytest.mark.named_runs
def test_the_agent_is_told_in_full_when_the_outcome_is_unknown(
    client: TestClient, tmp_path: Path, integration: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Has the agent carry out an approved creation while Linear's answer is lost.

    Checks the agent is told word for word to reconcile with the operation's integration, and the
    log says, in full, that its client failed.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)
    told = naming(_AGENT_TOLD["unknown"], integration)
    with (
        caplog.at_level(logging.ERROR, logger="proxy.core.execution"),
        integration_named(integration),
        patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()),
    ):
        refused = create_issue(client, approval_id, error=told)
    shown_to_agent = [block["text"] for block in refused["content"] if block["type"] == "text"]
    assert shown_to_agent == [f"Error executing tool create_linear_issue: {told}"]
    key = stored(client, approval_id).idempotency_key
    assert (
        f"{integration} adapter failed; operation left unknown adapter=MOCK "
        f"exception_type=TimeoutError run_id=run-safety key={key}"
    ) in caplog.messages
