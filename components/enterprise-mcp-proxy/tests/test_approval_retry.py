"""Approvals the gateway could not carry out at once, and tries again by itself.

Linear being out of reach is the mock adapter's `ensure_ready` refusing. The running-gateway tests
shorten the schedule, so its passes follow each other within milliseconds.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from proxy.background.resumption import ApprovalResumer
from proxy.core.decisions import ApprovalDecision
from proxy.core.errors import NotSent, NotSentCredentialRefused, OperationConflict
from proxy.core.execution import OperationExecution
from proxy.core.integration_errors import IntegrationBusy
from proxy.core.service import ProxyService
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.errors import (
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.linear import LinearGraphQLAdapter
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import ProxyStore
from proxy.settings import ProxySettings
from support import postgres
from support.gateway_helpers import (
    ANOTHER_TEAM,
    INTEGRATIONS,
    OPERATOR_ID,
    MockLinearAdapter,
    agent_client,
    approve_in_store,
    approve_without_executing,
    call_tool,
    change_state,
    create_issue,
    decide,
    expire_all_proposals,
    gateway_app,
    gateway_client,
    gateway_service,
    gateway_settings,
    gateway_store,
    integration_named,
    linear_settings,
    naming,
    outcome,
    pass_time,
    proposal_payload,
    propose,
    replica_clock_ahead,
    seconds_held,
    stored,
    until_a_writer_waits,
    wait_for_state,
)
from support.simulated_linear import CLIENT_ID, CLIENT_SECRET, SimulatedLinear, refused_credential

TEAM = "00000000-0000-4000-8000-000000000001"


class Linear:
    """Whether Linear can be called, and how often the gateway asked and created."""

    def __init__(self) -> None:
        self.reachable = False
        self.checks = 0
        self.creations = 0

    def ensure_ready(self) -> None:
        self.checks += 1
        if not self.reachable:
            raise LinearUnavailable()

    def wait_for_checks(self, more: int) -> None:
        """Returns once the gateway has asked `more` times again: its passes are running."""
        wanted = self.checks + more
        deadline = time.monotonic() + 10
        while self.checks < wanted and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.checks >= wanted, "the gateway stopped trying"


@pytest.fixture
def linear() -> Iterator[Linear]:
    state = Linear()
    create = MockLinearAdapter.create_issue

    def counted(adapter: MockLinearAdapter, **fields: object) -> object:
        state.creations += 1
        return create(adapter, **fields)

    with (
        patch.object(MockLinearAdapter, "ensure_ready", lambda _: state.ensure_ready()),
        patch.object(MockLinearAdapter, "create_issue", counted),
    ):
        yield state


@pytest.fixture
def quick_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passes every 50 ms, over approvals at least a second old.

    The grace keeps the order production has: an approval is first the operator's own attempt, and
    only then the passes'. Without it a pass can claim the approval between that attempt and the
    page reporting it, and the page shows it executing.
    """
    monkeypatch.setattr("proxy.server.RESUME_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr("proxy.server.RESUME_GRACE", timedelta(seconds=1))


def _proposals(service: ProxyService, *run_ids: str) -> list[str]:
    caller = CallerIdentity(user_id="agent")
    return [
        service.proposals.answer(
            request=CreateLinearIssueRequest(**proposal_payload(run_id=run_id)), caller=caller
        ).approval_request_id
        for run_id in run_ids
    ]


def _approved_proposals(service: ProxyService, *run_ids: str) -> list[str]:
    """Proposals approved in the store and never executed."""
    approval_ids = _proposals(service, *run_ids)
    for approval_id in approval_ids:
        approve_in_store(service.store, approval_id)
    return approval_ids


def _left_approved(settings: ProxySettings, *run_ids: str) -> list[str]:
    """The same, left behind by a gateway that has stopped."""
    service = gateway_service(settings)
    approval_ids = _approved_proposals(service, *run_ids)
    service.store.close()
    return approval_ids


@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_an_approval_is_carried_out_once_linear_can_be_called(
    tmp_path: Path, linear: Linear
) -> None:
    """Approves a proposal while Linear cannot be called, lets the gateway fail a few more times,
    then makes Linear reachable.

    Checks the gateway creates the issue by itself, once, with no agent and no restart, and that
    nothing was created before.
    """
    with agent_client(gateway_settings(tmp_path)) as client:
        approval_id = propose(client)
        answer = decide(client, approval_id)
        assert outcome(answer) == "approved" and "keeps trying" in answer.text
        linear.wait_for_checks(3)
        assert linear.creations == 0

        linear.reachable = True
        wait_for_state(client, approval_id, "completed")
        time.sleep(0.2)
        events = client.get("/trace/run-safety").json()["events"]

    assert linear.creations == 1
    executed = [e for e in events if e["event_type"] == "tool.create_linear_issue.executed"]
    assert [event["details"]["executed_by"] for event in executed] == ["gateway"]


@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_a_withdrawn_approval_is_not_tried_again(tmp_path: Path, linear: Linear) -> None:
    """Approves two proposals while Linear cannot be called, withdraws the first, then makes
    Linear reachable.

    Checks the second is carried out, so the gateway did try, and the first never is.
    """
    with agent_client(gateway_settings(tmp_path)) as client:
        withdrawn, kept = (
            propose(client, run_id=run_id) for run_id in ("run-withdrawn", "run-kept")
        )
        for approval_id in (withdrawn, kept):
            assert outcome(decide(client, approval_id)) == "approved"
        rejected = decide(client, withdrawn, reject=True, justification="Changed my mind")
        assert rejected.status_code == 200

        linear.reachable = True
        wait_for_state(client, kept, "completed")
        state = stored(client, withdrawn).state.value

    assert state == "rejected"
    assert linear.creations == 1


@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_an_unknown_outcome_is_never_tried_again(tmp_path: Path, linear: Linear) -> None:
    """Loses Linear's answer to one creation, then lets the gateway carry out another approval.

    Checks the passes that executed the second left the first alone: its issue may exist.
    """
    linear.reachable = True
    with agent_client(gateway_settings(tmp_path)) as client:
        lost, waiting = (propose(client, run_id=run_id) for run_id in ("run-lost", "run-waiting"))
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            assert outcome(decide(client, lost)) == "unknown"
        linear.reachable = False
        assert outcome(decide(client, waiting)) == "approved"
        linear.reachable = True
        wait_for_state(client, waiting, "completed")
        state = stored(client, lost).state.value

    assert state == "unknown"
    assert linear.creations == 1


@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_a_failed_pass_stops_neither_the_gateway_nor_the_next_one(
    tmp_path: Path, linear: Linear
) -> None:
    """Starts the gateway on an approval a stop cut off, with the first read of the last approval
    and the first two reads of the waiting approvals failing as a locked database would.

    Checks the gateway keeps running and a later pass carries the approval out.
    """
    settings = gateway_settings(tmp_path)
    linear.reachable = True
    (approval_id,) = _left_approved(settings, "run-a")
    read = ProxyStore.list_unexecuted_approvals
    last = ProxyStore.last_unexecuted_approval
    failures = [OSError("connection to the database lost")] * 2
    end_failures = [OSError("connection to the database lost")]

    def flaky(self: ProxyStore, **bounds: Any) -> list[tuple[datetime, str]]:
        if failures:
            raise failures.pop()
        return read(self, **bounds)

    def flaky_end(self: ProxyStore, **bounds: Any) -> datetime | None:
        if end_failures:
            raise end_failures.pop()
        return last(self, **bounds)

    with (
        patch.object(ProxyStore, "list_unexecuted_approvals", flaky),
        patch.object(ProxyStore, "last_unexecuted_approval", flaky_end),
        TestClient(gateway_app(settings)) as client,
    ):
        wait_for_state(client, approval_id, "completed")

    assert failures == [] and end_failures == []


@pytest.mark.named_runs
def test_a_stop_waits_for_one_resumed_approval_not_for_all(tmp_path: Path, linear: Linear) -> None:
    """Starts the gateway on four approvals with a Linear that takes half a second each, and stops
    it during the first.

    Checks the one in flight finishes, and the others are left approved for the next start.
    """
    settings = gateway_settings(tmp_path)
    linear.reachable = True
    approval_ids = _left_approved(settings, "run-a", "run-b", "run-c", "run-d")
    create = MockLinearAdapter.create_issue
    started = threading.Event()

    def slow(adapter: MockLinearAdapter, **fields: object) -> object:
        started.set()
        time.sleep(0.5)
        return create(adapter, **fields)

    with patch.object(MockLinearAdapter, "create_issue", slow), TestClient(gateway_app(settings)):
        assert started.wait(10)

    store = gateway_store(settings)
    proposals = [store.get_proposal(approval_id) for approval_id in approval_ids]
    # Approved within one tick of the clock, any of them may come first.
    assert sorted(proposal.state.value for proposal in proposals if proposal is not None) == [
        "approved",
        "approved",
        "approved",
        "completed",
    ]


@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_a_creation_that_never_left_is_tried_again(tmp_path: Path, linear: Linear) -> None:
    """Approves a proposal while no connection to Linear opens, which shows only after the
    operation was claimed, and lets the connection recover later.

    Checks the claim is released each time, the audit trail says nothing was sent, and the issue
    is created once by the gateway itself.
    """
    linear.reachable = True
    create = MockLinearAdapter.create_issue
    connected = threading.Event()
    attempts = []

    def refused(adapter: MockLinearAdapter, **fields: object) -> object:
        attempts.append(fields["idempotency_key"])
        if not connected.is_set():
            raise LinearUnavailable()
        return create(adapter, **fields)

    with (
        patch.object(MockLinearAdapter, "create_issue", refused),
        agent_client(gateway_settings(tmp_path)) as client,
    ):
        approval_id = propose(client)
        assert outcome(decide(client, approval_id)) == "approved"
        linear.wait_for_checks(3)
        connected.set()
        wait_for_state(client, approval_id, "completed")
        events = [e["event_type"] for e in client.get("/trace/run-safety").json()["events"]]

    assert linear.creations == 1
    assert events.count("tool.create_linear_issue.not_sent") == len(attempts) - 1 >= 2
    assert events.count("tool.create_linear_issue.executed") == 1
    assert "tool.create_linear_issue.unknown" not in events


@pytest.mark.named_runs
def test_a_released_approval_can_still_be_withdrawn_and_is_used_once(
    tmp_path: Path, linear: Linear
) -> None:
    """Approves two proposals while no connection to Linear opens, then withdraws one and carries
    the other out.

    Checks a released claim leaves a plain approval behind: the withdrawn one is refused for good,
    and the other is executed once, however often it is resumed.
    """
    linear.reachable = True
    service = gateway_service(gateway_settings(tmp_path))
    withdrawn, kept = _approved_proposals(service, "run-withdrawn", "run-kept")
    with patch.object(MockLinearAdapter, "create_issue", side_effect=LinearUnavailable()):
        assert service.execution.resume(withdrawn) is False
        assert service.execution.resume(kept) is False
    proposal = service.decisions.inspect_approval(withdrawn)
    assert proposal.state.value == "approved" and proposal.used_at is None

    service.decisions.reject(
        approval_request_id=withdrawn,
        decision=ApprovalDecision(
            request_hash=proposal.request_hash, justification="Changed my mind"
        ),
        approver_id=OPERATOR_ID,
    )
    for approval_id in (withdrawn, kept, kept):
        service.execution.resume(approval_id)

    assert service.decisions.inspect_approval(withdrawn).state.value == "rejected"
    assert service.decisions.inspect_approval(kept).state.value == "completed"
    assert linear.creations == 1


@pytest.mark.named_runs
def test_a_pass_stops_at_the_first_connection_that_does_not_open(
    tmp_path: Path, linear: Linear
) -> None:
    """Starts the gateway on three approvals while no connection to Linear opens.

    Checks only the first was tried: each would have waited out the connection timeout in turn.
    """
    settings = gateway_settings(tmp_path)
    linear.reachable = True
    _left_approved(settings, "run-a", "run-b", "run-c")

    with (
        patch.object(MockLinearAdapter, "create_issue", side_effect=LinearUnavailable()) as create,
        TestClient(gateway_app(settings)),
    ):
        deadline = time.monotonic() + 10
        while create.call_count == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)

    assert create.call_count == 1


@pytest.mark.named_runs
def test_an_approval_for_another_target_does_not_hold_up_the_rest(
    tmp_path: Path, linear: Linear
) -> None:
    """Resumes an approval given for another Linear team than the gateway now serves.

    Checks it is left alone and does not count as Linear being out of reach, so a pass goes on.
    """
    linear.reachable = True
    (elsewhere,) = _left_approved(gateway_settings(tmp_path), "run-a")
    now = gateway_service(gateway_settings(tmp_path, linear=linear_settings(team_id=ANOTHER_TEAM)))

    assert now.execution.resume(elsewhere) is True
    assert now.decisions.inspect_approval(elsewhere).state.value == "approved"
    assert linear.creations == 0


def _refusing() -> SimulatedLinear:
    """Linear at the network, refusing the gateway's credential until the test sets `answer` to
    None, as somebody fixing it would."""
    return SimulatedLinear(answer=refused_credential, prefix="OPS")


def _limiting(retry_after: str | None, code: str = "RATELIMITED") -> SimulatedLinear:
    """Linear at the network, with its rate limit reached until the test sets `answer` to None."""
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    errors = [{"message": "Rate limit exceeded", "extensions": {"code": code}}]
    return SimulatedLinear(
        answer=lambda request: httpx2.Response(429, headers=headers, json={"errors": errors}),
        prefix="OPS",
    )


def _linear_service(tmp_path: Path, linear: SimulatedLinear) -> ProxyService:
    """A gateway with fresh application credentials, connected to the simulated team."""
    settings = gateway_settings(
        tmp_path,
        linear=linear_settings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
    )
    return gateway_service(settings, adapter=linear.adapter(TEAM))


@pytest.mark.named_runs
def test_a_refused_credential_keeps_the_approval_for_when_it_is_fixed(tmp_path: Path) -> None:
    """Approves a proposal while Linear refuses both tokens, then starts the gateway again once
    its credential works.

    Checks the operator is told it was the credential, the audit trail says nothing was acted on,
    the operation is `approved` and not `unknown`, and the restarted gateway creates the issue once.
    """
    linear = _refusing()
    service = _linear_service(tmp_path, linear)
    (approval_id,) = _proposals(service, "run-a")
    _approve(service, approval_id)
    outcome = service.decisions.carry_out(approval_id)
    assert outcome.status == "approved" and "refused the gateway's credential" in outcome.message
    events = service.store.list_events_for_run("run-a")
    assert events[-1]["event_type"] == "tool.create_linear_issue.not_sent"
    assert events[-1]["details"]["reason"] == "credential_refused"
    service.store.close()

    linear.answer = None
    restarted = _linear_service(tmp_path, linear)
    restarted.execution.starting()
    assert _waiting(restarted) == [approval_id]
    for _ in range(2):
        restarted.execution.resume(approval_id)
    assert restarted.decisions.approval_status(approval_id).status == "completed"
    assert linear.requests == 3


@pytest.mark.parametrize(
    ("refusal", "lifted"), [("credential_refused", True), ("rate_limited", False)]
)
def test_a_starting_gateway_lifts_only_the_hold_its_credential_caused(
    tmp_path: Path, refusal: str, lifted: bool
) -> None:
    """Holds Linear back for an hour after three credential refusals in a row, once for the
    credential and once for Linear's rate limit, then starts the gateway.

    Checks the start counts credential refusals afresh, lifts the credential's hold, since the
    gateway may have been given a new credential nobody has refused yet, and keeps the rate
    limit's, which Linear set.
    """
    settings = gateway_settings(tmp_path)
    until = datetime.now(UTC) + timedelta(hours=1)
    assert (
        change_state(
            settings,
            "UPDATE integration_backoff SET refusal = :refusal, retry_at = :until, "
            "credential_refusals = 3 WHERE integration = 'linear'",
            refusal=refusal,
            until=until,
        )
        == 1
    )

    with gateway_client(settings):
        pass

    store = gateway_store(settings)
    try:
        held = store.backoff("linear")
    finally:
        store.close()
    assert held.credential_refusals == 0
    assert (held.refusal, held.retry_at) == ((None, None) if lifted else (refusal, until))


@pytest.mark.named_runs
def test_a_refused_credential_is_tried_less_and_less_often(tmp_path: Path) -> None:
    """Runs the gateway's pass every thirty seconds for an hour over an approval whose credential
    Linear keeps refusing, with an agent repeating its call after each.

    Checks Linear is asked a handful of times and the agent is refused without asking it, and that
    the approval is carried out once the credential works.
    """
    linear = _refusing()
    service = _linear_service(tmp_path, linear)
    (approval_id,) = _approved_proposals(service, "run-a")
    settings = gateway_settings(tmp_path)
    request = CreateLinearIssueRequest(
        **proposal_payload(run_id="run-a", approval={"approval_request_id": approval_id})
    )
    caller = CallerIdentity(user_id="agent")
    for _ in range(120):
        for waiting in _waiting(service):
            service.execution.resume(waiting)
        with pytest.raises(NotSentCredentialRefused):
            service.proposals.answer(request=request, caller=caller)
        pass_time(settings, 30)
    assert 4 <= linear.requests // 2 <= 8
    assert linear.requests % 2 == 0
    assert service.decisions.approval_status(approval_id).status == "approved"

    linear.answer = None
    pass_time(settings, 900)
    assert _waiting(service) == [approval_id]
    assert service.execution.resume(approval_id) is True
    assert service.decisions.approval_status(approval_id).status == "completed"

    # A credential that worked in between starts the count again.
    linear.answer = refused_credential
    (second,) = _approved_proposals(service, "run-b")
    assert service.execution.resume(second) is False
    assert service.execution.resumable() == []
    pass_time(settings, 61)
    assert _waiting(service) == [second]


def _approve(service: ProxyService, approval_id: str) -> None:
    service.decisions.approve(
        approval_request_id=approval_id,
        decision=ApprovalDecision(
            request_hash=service.decisions.inspect_approval(approval_id).request_hash,
            justification="Checked against SLA",
        ),
        approver_id=OPERATOR_ID,
    )


@pytest.mark.named_runs
def test_an_operators_approval_waits_for_a_refused_credential_too(tmp_path: Path) -> None:
    """Approves two proposals one after the other while Linear refuses the gateway's tokens, then
    restores access and lets the wait pass.

    Checks only the first approval reaches Linear, once per token, that both operators are told why
    nothing was created, and that both approvals are carried out afterwards.
    """
    linear = _refusing()
    service = _linear_service(tmp_path, linear)
    settings = gateway_settings(tmp_path)
    approval_ids = _proposals(service, "run-a", "run-b")
    for approval_id in approval_ids:
        _approve(service, approval_id)
        outcome = service.decisions.carry_out(approval_id)
        assert outcome.status == "approved"
        assert "refused the gateway's credential" in outcome.message
    assert linear.requests == 2

    linear.answer = None
    pass_time(settings, 61)
    assert [service.execution.resume(waiting) for waiting in _waiting(service)] == [
        True,
        True,
    ]
    assert {service.decisions.approval_status(one).status for one in approval_ids} == {"completed"}


@pytest.mark.named_runs
def test_a_credential_refused_for_weeks_is_still_tried(tmp_path: Path) -> None:
    """Has Linear refuse 1100 executions, each after the longest wait.

    Checks the wait never grows past fifteen minutes, nor out of what a number can hold.
    """
    linear = _refusing()
    service = _linear_service(tmp_path, linear)
    settings = gateway_settings(tmp_path)
    (approval_id,) = _approved_proposals(service, "run-a")
    for _ in range(1100):
        assert service.execution.resume(approval_id) is False
        pass_time(settings, 900)
    assert linear.requests == 2200


@pytest.mark.named_runs
def test_calls_refused_together_count_as_one_refusal(tmp_path: Path) -> None:
    """Has four executions already on their way when Linear refuses the gateway's tokens.

    Checks the wait is the first one, a minute, and not doubled for each of them.
    """
    together = threading.Barrier(4)

    def all_at_once(request: httpx2.Request) -> httpx2.Response:
        together.wait(10)
        return refused_credential(request)

    linear = SimulatedLinear(answer=all_at_once)
    service = _linear_service(tmp_path, linear)
    settings = gateway_settings(tmp_path)
    approval_ids = _approved_proposals(service, "run-a", "run-b", "run-c", "run-d")
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(service.execution.resume, approval_ids)) == [False] * 4
    assert linear.requests == 8
    assert service.execution.resumable() == []
    pass_time(settings, 61)
    assert len(service.execution.resumable()) == 4


@pytest.mark.parametrize("damage", ['"cut-off"', "[]", None], ids=["string", "list", "none"])
@pytest.mark.usefixtures("quick_schedule")
@pytest.mark.named_runs
def test_a_damaged_proposal_does_not_hold_up_the_rest(
    tmp_path: Path, linear: Linear, damage: str | None
) -> None:
    """Starts the gateway on two approvals, the older with a stored request that cannot be read.

    Checks the other is carried out, and the damaged one stays as it is and creates nothing.
    """
    settings = gateway_settings(tmp_path)
    linear.reachable = True
    damaged, sound = _left_approved(settings, "run-damaged", "run-sound")
    change_state(
        settings,
        "UPDATE operations SET request = CAST(:damage AS jsonb), "
        "approved_at = '2020-01-01T00:00:00+00:00' WHERE approval_request_id = :id",
        damage=damage,
        id=damaged,
    )
    with gateway_client(settings) as client:
        wait_for_state(client, sound, "completed")
        refused = decide(client, damaged, reject=True)
        left = stored(client, damaged)
    assert refused.status_code == 409 and "no stored request" in refused.text
    assert left.state.value == "approved" and left.request is None
    assert linear.creations == 1


@pytest.mark.parametrize("retry_after,waits", [("90", 90), (None, 60), ("0", 1), ("999999", 3600)])
@pytest.mark.named_runs
def test_linears_rate_limit_keeps_the_approval_and_is_respected(
    tmp_path: Path, retry_after: str | None, waits: int
) -> None:
    """Approves two proposals while Linear's rate limit is reached.

    Checks nothing is `unknown`: the operators are told, the trail says nothing was sent, Linear is
    asked once for both and not again before it said, and then both issues are created.
    """
    linear = _limiting(retry_after)
    service = _linear_service(tmp_path, linear)
    settings = gateway_settings(tmp_path)
    approval_ids = _proposals(service, "run-a", "run-b")
    for approval_id in approval_ids:
        _approve(service, approval_id)
        outcome = service.decisions.carry_out(approval_id)
        assert outcome.status == "approved" and "rate limit" in outcome.message
    assert linear.requests == 1
    event = service.store.list_events_for_run("run-a")[-1]
    assert event["event_type"] == "tool.create_linear_issue.not_sent"
    assert event["details"]["reason"] == "rate_limited"

    linear.answer = None
    pass_time(settings, waits / 2)
    assert service.execution.resumable() == []
    pass_time(settings, waits)
    assert [service.execution.resume(one) for one in _waiting(service)] == [True, True]
    assert {service.decisions.approval_status(one).status for one in approval_ids} == {"completed"}
    assert linear.requests == 3


@pytest.mark.named_runs
def test_a_429_that_is_not_the_limiters_leaves_the_outcome_unknown(tmp_path: Path) -> None:
    """Answers a creation with a 429 that has another code, as something between the gateway and
    Linear could after passing it on. Checks the outcome is unknown, and nothing tries again."""
    service = _linear_service(tmp_path, _limiting("60", code="UPSTREAM"))
    (approval_id,) = _proposals(service, "run-a")
    _approve(service, approval_id)
    assert service.decisions.carry_out(approval_id).status == "unknown"
    assert service.execution.resumable() == []


@pytest.mark.parametrize(("hold", "seconds"), [("rate_limited", 30), ("credential_refused", 60)])
@pytest.mark.named_runs
def test_a_hold_lasts_as_long_as_linear_asked_whatever_the_replicas_clock_says(
    tmp_path: Path, hold: str, seconds: int
) -> None:
    """Has a replica whose clock is ten minutes ahead of the database's hold Linear, for a rate
    limit of 30 seconds and for a refused credential, whose first wait is a minute.

    Checks the hold ends that many seconds from now by the database's clock, not ten minutes later.
    """
    service = _linear_service(tmp_path, _refusing())
    settings = gateway_settings(tmp_path)
    (approval_id,) = _approved_proposals(service, "run-a")
    with replica_clock_ahead(10, "proxy.core.execution", "proxy.persistence.store"):
        if hold == "rate_limited":
            service.execution._unreachable(IntegrationBusy(seconds))
        else:
            assert service.execution.resume(approval_id) is False
    assert service.store.backoff("linear").refusal == hold
    assert seconds - 10 < seconds_held(settings, "linear") <= seconds


@pytest.mark.named_runs
def test_a_short_rate_limit_does_not_cut_a_longer_wait_short(tmp_path: Path) -> None:
    """Has two calls already on their way come back with waits of 300 and 5 seconds. Checks nothing
    asks Linear again before the longer one is over."""
    service = _linear_service(tmp_path, _refusing())
    settings = gateway_settings(tmp_path)
    _approved_proposals(service, "run-a")
    for seconds in (300.0, 5.0):
        service.execution._unreachable(IntegrationBusy(seconds))
    pass_time(settings, 299)
    assert service.execution.resumable() == []
    pass_time(settings, 2)
    assert len(service.execution.resumable()) == 1


@pytest.mark.named_runs
def test_an_outage_costs_one_attempt_per_pass(tmp_path: Path, linear: Linear) -> None:
    """Asks for the approvals to resume while three wait on a Linear that cannot be called.

    Checks Linear was asked once, not once per approval, and none is offered; then, reachable, all
    three are.
    """
    service = gateway_service(gateway_settings(tmp_path))
    assert service.execution.resumable() == []
    assert linear.checks == 0, "nothing waits, so Linear is not asked"
    waiting = _approved_proposals(service, "run-a", "run-b", "run-c")

    assert service.execution.resumable() == []
    assert linear.checks == 1

    linear.reachable = True
    assert sorted(_waiting(service)) == sorted(waiting)


def _waiting(service: ProxyService) -> list[str]:
    """The approvals a pass would carry out first, by id."""
    return [approval_id for _, approval_id in service.execution.resumable()]


def _resume_pass(service: ProxyService) -> None:
    """Runs the gateway's own pass over every kind's approvals nothing has executed, once."""
    resumer = ApprovalResumer(
        executions=service.executions,
        limiter=anyio.CapacityLimiter(1),
        monitor=None,
        interval_seconds=60,
        grace=timedelta(0),
    )
    anyio.run(resumer.resume_approvals)


@pytest.mark.named_runs
def test_a_backlog_larger_than_a_batch_is_carried_out_whole_a_batch_at_a_time(
    tmp_path: Path, linear: Linear, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves five approvals unexecuted and runs one pass with batches of two.

    Checks every approval is carried out, in the order it was approved, that no read of the
    waiting approvals returned more than a batch, and that Linear was asked whether it can be
    called once for the pass and once for each approval carried out, not once per batch.
    """
    linear.reachable = True
    service = gateway_service(gateway_settings(tmp_path))
    waiting = _approved_proposals(service, *(f"run-{number}" for number in range(5)))
    monkeypatch.setattr("proxy.core.execution.RESUME_BATCH", 2)
    sizes: list[int] = []
    read = ProxyStore.list_unexecuted_approvals
    resume = OperationExecution.resume
    resumed: list[str] = []

    def sized(self: ProxyStore, **bounds: Any) -> list[Any]:
        found = read(self, **bounds)
        sizes.append(len(found))
        return found

    def noted(execution: OperationExecution[Any, Any, Any, Any], approval_request_id: str) -> bool:
        resumed.append(approval_request_id)
        return resume(execution, approval_request_id)

    with (
        patch.object(ProxyStore, "list_unexecuted_approvals", sized),
        patch.object(OperationExecution, "resume", noted),
    ):
        _resume_pass(service)

    assert resumed == waiting
    assert [service.decisions.approval_status(one).status for one in waiting] == ["completed"] * 5
    assert max(sizes) == 2
    assert linear.checks == 1 + len(waiting)


def _carried_out_by_the_passes(
    service: ProxyService, count: int, after_first: Callable[[], None] = lambda: None
) -> list[tuple[str, bool]]:
    """Starts the gateway's passes, the one at startup and then the scheduled ones, until `count`
    approvals were carried out. Returns each in the order it was, with whether the startup pass
    was over by then. `after_first` runs as the first is carried out."""
    real_sleep = anyio.sleep
    startup_over = False
    resumed: list[tuple[str, bool]] = []
    resume = OperationExecution.resume

    def noted(execution: OperationExecution[Any, Any, Any, Any], approval_request_id: str) -> bool:
        resumed.append((approval_request_id, startup_over))
        if len(resumed) == 1:
            after_first()
        return resume(execution, approval_request_id)

    async def sleeping(seconds: float) -> None:
        nonlocal startup_over
        startup_over = True
        await real_sleep(0.05)

    resumer = ApprovalResumer(
        executions=service.executions,
        limiter=anyio.CapacityLimiter(1),
        monitor=None,
        interval_seconds=0.05,
        grace=timedelta(0),
    )

    async def start() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(resumer.run, group)
            with anyio.fail_after(10):
                while len(resumed) < count:
                    await real_sleep(0.01)
            group.cancel_scope.cancel()

    with patch.object(OperationExecution, "resume", noted), patch("anyio.sleep", sleeping):
        anyio.run(start)
    return resumed


@pytest.mark.named_runs
def test_the_startup_pass_leaves_an_approval_given_after_it_began_to_the_next_pass(
    tmp_path: Path, linear: Linear, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves three approvals unexecuted, starts the gateway's passes with batches of two, and has
    a fourth proposal approved as the first is carried out.

    Checks the three are carried out by the startup pass, and the fourth, approved after it began,
    by the next pass.
    """
    linear.reachable = True
    service = gateway_service(gateway_settings(tmp_path))
    waiting = _approved_proposals(service, "run-a", "run-b", "run-c")
    (late,) = _proposals(service, "run-late")
    monkeypatch.setattr("proxy.core.execution.RESUME_BATCH", 2)

    resumed = _carried_out_by_the_passes(
        service, 4, after_first=lambda: approve_in_store(service.store, late)
    )

    assert resumed == [(one, False) for one in waiting] + [(late, True)]


@pytest.mark.named_runs
def test_the_startup_pass_carries_out_an_approval_dated_ahead_of_the_gateway_that_started(
    tmp_path: Path, linear: Linear
) -> None:
    """Leaves two approvals unexecuted, the second dated half a minute ahead of the clock of the
    gateway that starts, as a replica whose clock runs ahead dates it, and starts the passes.

    Checks both are carried out by the startup pass: they were given before it began.
    """
    linear.reachable = True
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    waiting = _approved_proposals(service, "run-a", "run-b")
    change_state(
        settings,
        "UPDATE operations SET approved_at = now() + interval '30 seconds' "
        "WHERE approval_request_id = :approval_id",
        approval_id=waiting[1],
    )

    resumed = _carried_out_by_the_passes(service, 2)

    assert resumed == [(one, False) for one in waiting]


@pytest.mark.named_runs
def test_the_startup_pass_takes_nothing_that_came_after_it_found_the_queue_empty(
    tmp_path: Path, linear: Linear
) -> None:
    """Has a proposal approved just after the startup pass read the end of a queue with nothing in
    it, and starts the passes.

    Checks the approval is carried out by the next pass, not by the startup one.
    """
    linear.reachable = True
    service = gateway_service(gateway_settings(tmp_path))
    (late,) = _proposals(service, "run-late")
    last = ProxyStore.last_unexecuted_approval

    def approving_after(self: ProxyStore, **bounds: Any) -> datetime | None:
        found = last(self, **bounds)
        approve_in_store(service.store, late)
        return found

    with patch.object(ProxyStore, "last_unexecuted_approval", approving_after):
        resumed = _carried_out_by_the_passes(service, 1)

    assert resumed == [(late, True)]


@pytest.mark.named_runs
def test_an_approval_that_stays_approved_is_tried_once_in_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves five approvals unexecuted, has every attempt to carry one out leave it approved, as
    one the rules refuse today does, and runs one pass with batches of two.

    Checks each approval is tried once: the pass goes on past the ones that stay approved, and
    does not read the first batch again.
    """
    service = gateway_service(gateway_settings(tmp_path))
    waiting = _approved_proposals(service, *(f"run-{number}" for number in range(5)))
    monkeypatch.setattr("proxy.core.execution.RESUME_BATCH", 2)
    tried: list[str] = []

    def leaves_approved(
        _: OperationExecution[Any, Any, Any, Any], approval_request_id: str
    ) -> bool:
        tried.append(approval_request_id)
        assert len(tried) <= len(waiting), "a pass tried an approval again"
        return True

    with patch.object(OperationExecution, "resume", leaves_approved):
        _resume_pass(service)

    assert tried == waiting


@pytest.mark.named_runs
def test_a_scheduled_pass_leaves_an_approval_just_given_to_its_own_request(
    tmp_path: Path, linear: Linear
) -> None:
    """Asks for approvals given at least thirty seconds ago when the only one is new.

    Checks it is left to the request that is carrying it out, while a start, which no request
    survives, takes it at once.
    """
    linear.reachable = True
    service = gateway_service(gateway_settings(tmp_path))
    waiting = _approved_proposals(service, "run-a")

    half_a_minute_ago = datetime.now(UTC) - timedelta(seconds=30)
    assert service.execution.resumable(approved_before=half_a_minute_ago) == []
    assert _waiting(service) == waiting


@pytest.mark.named_runs
def test_a_restart_right_after_approval_still_creates_the_issue(
    client: TestClient, tmp_path: Path
) -> None:
    """Leaves a proposal approved but unexecuted, as a stop between the two would, then starts a
    second gateway over the same database.

    Checks the restarted gateway carries the approval out without any agent coming back, and that
    the agent's eventual retry replays the issue it created.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)

    with gateway_client(gateway_settings(tmp_path)) as restarted:
        wait_for_state(restarted, approval_id, "completed")

    retry = create_issue(client, approval_id)
    assert retry["idempotent_replay"] is True


@pytest.mark.named_runs
def test_a_restart_leaves_an_expired_approval_unexecuted(
    client: TestClient, tmp_path: Path
) -> None:
    """Leaves two proposals approved but unexecuted, lets the older one expire, then restarts.

    Waits until the restarted gateway has carried out the live approval, so its pass over the
    interrupted ones is over, and checks it left the expired one alone: an approval that outlived
    its proposal is stale, and the operator has to see the request again.
    """
    stale, live = (propose(client, run_id=run_id) for run_id in ("run-stale", "run-live"))
    approve_without_executing(tmp_path, stale)
    approve_without_executing(tmp_path, live)
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET expires_at = '2000-01-01T00:00:00+00:00' "
        "WHERE approval_request_id = :id",
        id=stale,
    )

    with gateway_client(gateway_settings(tmp_path)) as restarted:
        wait_for_state(restarted, live, "completed")
        left = stored(restarted, stale)

    assert left.state.value == "approved" and left.used_at is None


@pytest.mark.named_runs
def test_an_approval_waits_while_linear_cannot_be_called(client: TestClient) -> None:
    """Approves a proposal while the adapter cannot obtain a credential, then lets it recover.

    Checks the approval stays approved rather than unknown, because nothing was sent; that the
    agent's retry is told Linear cannot be called and nothing was started; and that once Linear
    can be called, the same retry creates the issue.
    """
    payload = proposal_payload()
    approval_id = propose(client)
    retry = {**payload, "approval": {"approval_request_id": approval_id}}
    with patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()):
        state = outcome(decide(client, approval_id))
        call_tool(client, "create_linear_issue", retry, error="nothing was sent")

    assert state == "approved"
    created = call_tool(client, "create_linear_issue", retry)
    assert created["status"] == "ok" and created["idempotent_replay"] is False


def _not_sent(service: ProxyService, run_id: str) -> list[dict[str, object]]:
    """The run's `not_sent` events: whose operation they are filed under, and their details."""
    return [
        {"caller_id": event["caller_id"], "details": event["details"]}
        for event in service.store.list_events_for_run(run_id)
        if event["event_type"] == "tool.create_linear_issue.not_sent"
    ]


@pytest.mark.parametrize(
    ("refusal", "reason", "retry_asks"),
    [
        (LinearUnavailable(), "not_reached", True),
        (LinearRefusedCredential(), "credential_refused", False),
        (LinearRateLimited(60), "rate_limited", False),
    ],
)
@pytest.mark.named_runs
def test_an_attempt_that_could_not_get_a_token_is_in_the_trail(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    refusal: LinearUnavailable,
    reason: str,
    retry_asks: bool,
) -> None:
    """Approves a proposal while the adapter cannot obtain a token from Linear, which shows
    before anything is claimed, then has the agent repeat its call.

    Checks the operator's attempt is in the audit trail as `not_sent`, under the operation's key,
    with the reason and as the gateway's, and in the log; that the operation stays approved and
    unclaimed; and that the agent's retry is recorded the same way, as the agent's, unless the
    refusal holds Linear back and the gateway asked nobody.
    """
    service = gateway_service(gateway_settings(tmp_path))
    try:
        (approval_id,) = _proposals(service, "run-a")
        _approve(service, approval_id)
        request = CreateLinearIssueRequest(
            **proposal_payload(run_id="run-a", approval={"approval_request_id": approval_id})
        )
        with (
            patch.object(MockLinearAdapter, "ensure_ready", side_effect=refusal),
            caplog.at_level(logging.WARNING, logger="proxy.core.execution"),
        ):
            assert service.decisions.carry_out(approval_id).status == "approved"
            operator_tried = _not_sent(service, "run-a")
            with pytest.raises(NotSent):
                service.proposals.answer(request=request, caller=CallerIdentity(user_id="agent"))
        agent_tried = _not_sent(service, "run-a")
        left = service.store.get_proposal(approval_id)
    finally:
        service.store.close()

    assert left is not None and left.state.value == "approved" and left.used_at is None
    key = left.idempotency_key
    gateway, agent = (
        {
            "caller_id": "agent",
            "details": {"idempotency_key": key, "reason": reason, "attempted_by": by},
        }
        for by in ("gateway", "agent")
    )
    assert operator_tried == [gateway]
    assert agent_tried == ([gateway, agent] if retry_asks else [gateway])
    logged = f"Nothing was sent to Linear reason={reason} run_id=run-a key="
    assert caplog.messages.count(logged + key) == len(agent_tried)


def _expire_once_a_writer_waits(
    settings: ProxySettings, approval_id: str, held: threading.Event
) -> None:
    """Holds the write lock, as another replica would, until a transaction waits for it, then has
    the approval expire, and lets go."""
    store = gateway_store(settings)
    try:
        with store.transaction():
            held.set()
            until_a_writer_waits(store)
            change_state(
                settings,
                "UPDATE operations SET expires_at = clock_timestamp() "
                "WHERE approval_request_id = :approval_id",
                approval_id=approval_id,
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    "settled_by",
    [
        "an operator",
        "another execution",
        "its expiry",
        "a new approval",
        "its expiry while it waited for another replica",
    ],
)
@pytest.mark.named_runs
def test_an_attempt_whose_approval_was_settled_while_it_waited_records_nothing(
    tmp_path: Path, settled_by: str
) -> None:
    """Has the agent repeat its call for an approved proposal while the adapter cannot obtain a
    token, and settles the approval while the adapter is being asked for one: an operator
    withdraws it, another execution claims it, it expires, it expires and the same request is
    proposed and approved again, under the same key, or it expires once the attempt waits for
    another replica's write.

    Checks the agent is told the operation changed rather than that the approval stands, that the
    audit trail records no attempt that sent nothing, and that the operation is as the settlement
    left it.
    """
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    pool = ThreadPoolExecutor(max_workers=1)
    holding: list[Future[None]] = []
    held = threading.Event()
    try:
        (approval_id,) = _proposals(service, "run-a")
        _approve(service, approval_id)
        approved = service.store.get_proposal(approval_id)
        assert approved is not None
        request = CreateLinearIssueRequest(
            **proposal_payload(run_id="run-a", approval={"approval_request_id": approval_id})
        )

        def settle_then_refuse() -> None:
            if settled_by == "an operator":
                service.decisions.reject(
                    approval_request_id=approval_id,
                    decision=ApprovalDecision(
                        request_hash=approved.request_hash, justification="No longer needed"
                    ),
                    approver_id=OPERATOR_ID,
                )
            elif settled_by == "its expiry":
                expire_all_proposals(tmp_path)
            elif settled_by == "a new approval":
                expire_all_proposals(tmp_path)
                (renewed,) = _proposals(service, "run-a")
                approve_in_store(service.store, renewed)
            elif settled_by == "its expiry while it waited for another replica":
                holding.append(
                    pool.submit(_expire_once_a_writer_waits, settings, approval_id, held)
                )
                assert held.wait(10)
            else:
                with service.store.transaction() as transaction:
                    assert transaction.claim_execution(
                        idempotency_key=approved.idempotency_key,
                        caller_id=approved.caller_id,
                        request_hash=approved.request_hash,
                        approval_request_id=approval_id,
                    )
            raise LinearUnavailable()

        with (
            patch.object(MockLinearAdapter, "ensure_ready", side_effect=settle_then_refuse),
            pytest.raises(OperationConflict, match="changed during execution"),
        ):
            service.proposals.answer(request=request, caller=CallerIdentity(user_id="agent"))
        for holder in holding:
            holder.result(10)
        tried = _not_sent(service, "run-a")
        left = service.store.get_proposal(approval_id)
    finally:
        pool.shutdown()
        service.store.close()

    assert tried == []
    assert left is not None
    states = {
        "an operator": "rejected",
        "another execution": "executing",
        "its expiry": "approved",
        "a new approval": "approved",
        "its expiry while it waited for another replica": "approved",
    }
    assert left.state.value == states[settled_by]


@pytest.mark.named_runs
def test_an_attempt_whose_record_is_not_committed_is_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Approves a proposal, and has the agent repeat its call while the adapter cannot obtain a
    token from Linear, with the database set to refuse to commit a transaction that records an
    attempt as `not_sent`.

    Checks the retry fails with the commit, that neither the trail nor the log tells of the
    attempt, and that the operation stays approved and unclaimed.
    """
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    try:
        (approval_id,) = _proposals(service, "run-a")
        _approve(service, approval_id)
        change_state(
            settings,
            "CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'commit refused'; END $$",
        )
        change_state(
            settings,
            "CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON run_events "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
            "WHEN (NEW.event_type = 'tool.create_linear_issue.not_sent') "
            "EXECUTE FUNCTION refuse_commit()",
        )
        with (
            patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()),
            caplog.at_level(logging.WARNING, logger="proxy.core.execution"),
            pytest.raises(DBAPIError) as refused,
        ):
            service.proposals.answer(
                request=CreateLinearIssueRequest(
                    **proposal_payload(
                        run_id="run-a", approval={"approval_request_id": approval_id}
                    )
                ),
                caller=CallerIdentity(user_id="agent"),
            )
        tried = _not_sent(service, "run-a")
        left = service.store.get_proposal(approval_id)
    finally:
        service.store.close()

    assert postgres.said(refused.value) == "commit refused"
    assert tried == []
    assert [message for message in caplog.messages if message.startswith("Nothing was sent")] == []
    assert left is not None and left.state.value == "approved" and left.used_at is None


@pytest.mark.named_runs
def test_an_agents_retry_that_sent_nothing_records_its_protocol_version(client: TestClient) -> None:
    """Approves a proposal while the adapter cannot obtain a token, then has the agent repeat its
    call over MCP, and reads the run through `GET /trace/{run_id}`.

    Checks the operator's attempt is recorded with no protocol version, and the agent's with the
    one its request declared, as every event an MCP call causes is.
    """
    approval_id = propose(client)
    retry = {**proposal_payload(), "approval": {"approval_request_id": approval_id}}
    with patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()):
        assert outcome(decide(client, approval_id)) == "approved"
        call_tool(client, "create_linear_issue", retry, error="nothing was sent")
    events = client.get("/trace/run-safety").json()["events"]

    versions = [
        event["details"].get("protocol_version")
        for event in events
        if event["event_type"] == "tool.create_linear_issue.not_sent"
    ]
    assert versions == [None, client.headers["MCP-Protocol-Version"]]


# What the agent and the operator are told, word for word, when Linear could not be reached.
_AGENT_TOLD = {
    "unreachable": (
        "Linear cannot be called right now, so nothing was sent and the operation was not "
        "started. The approval still stands, and the gateway keeps trying until it expires; "
        "repeat this call later for the result."
    ),
    "credential": (
        "Linear refused the gateway's credential, so nothing was created. The approval still "
        "stands until it expires. Somebody has to fix the credential; repeating this call sooner "
        "does not help."
    ),
    "rate_limit": (
        "Linear's rate limit is reached, so nothing was created. The approval still stands until "
        "it expires, and the gateway tries again when Linear allows it; repeat this call later for "
        "the result."
    ),
}
_OPERATOR_TOLD = {
    "unreachable": (
        "Approved, but not carried out: Linear could not be called or refused the gateway's "
        "credential, or the proposal no longer matches this gateway's Linear target. The gateway "
        "keeps trying until the proposal expires."
    ),
    "credential": (
        "Approved, but not carried out: Linear refused the gateway's credential and created "
        "nothing. Fix the credential and deploy the gateway again; it carries the approval out "
        "when it starts, if the proposal has not expired by then."
    ),
    "rate_limit": (
        "Approved, but not carried out yet: Linear's rate limit is reached, and nothing was "
        "created. The gateway tries again when Linear allows it, until the proposal expires."
    ),
}


@pytest.mark.parametrize("integration", INTEGRATIONS)
@pytest.mark.parametrize("refusal", ["unreachable", "credential", "rate_limit"])
@pytest.mark.named_runs
def test_the_agent_and_the_operator_are_told_in_full_why_nothing_was_sent(
    tmp_path: Path, refusal: str, integration: str
) -> None:
    """Approves a proposal while Linear cannot be called, refuses the gateway's credential, or has
    its rate limit reached, then has the agent repeat its call.

    Checks the operator's answer to the approval and the agent's refusal say so word for word,
    naming the operation's integration, both when it refuses and when the gateway refuses on its
    behalf.
    """
    simulated = {"credential": _refusing, "rate_limit": lambda: _limiting("60")}
    unreachable: AbstractContextManager[object] = nullcontext()
    if refusal in simulated:
        settings = gateway_settings(
            tmp_path,
            linear=linear_settings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
        )
        adapter: LinearGraphQLAdapter | MockLinearAdapter = simulated[refusal]().adapter(TEAM)
    else:
        settings = gateway_settings(tmp_path)
        adapter = MockLinearAdapter()
        unreachable = patch.object(
            MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()
        )
    with ExitStack() as opened:
        opened.callback(adapter.close)
        opened.enter_context(integration_named(integration))
        service = gateway_service(settings, adapter=adapter)
        opened.callback(service.store.close)
        (approval_id,) = _proposals(service, "run-a")
        _approve(service, approval_id)
        request = CreateLinearIssueRequest(
            **proposal_payload(run_id="run-a", approval={"approval_request_id": approval_id})
        )
        with unreachable:
            answer = service.decisions.carry_out(approval_id)
            with pytest.raises(NotSent) as refused:
                service.proposals.answer(request=request, caller=CallerIdentity(user_id="agent"))

    assert answer.status == "approved"
    assert answer.message == naming(_OPERATOR_TOLD[refusal], integration)
    assert str(refused.value) == naming(_AGENT_TOLD[refusal], integration)
