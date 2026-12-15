"""Notifications telling the on-call operator about operations that wait on them.

The receiver is an in-memory incoming webhook. The monitor is driven sweep by sweep, with its own
clock, except in the last test, which checks the running gateway sweeps on its own.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from proxy.background.notifications import AttentionMonitor, WebhookNotifier, Wording
from proxy.core.decisions import ApprovalDecision
from proxy.identity.persons import CallerIdentity
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import AttentionWindow
from proxy.settings import ProxySettings
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    AGENT_ID,
    OPERATOR_ID,
    PUBLIC_BASE_URL,
    approve_in_store,
    change_state,
    commit,
    gateway_app,
    gateway_service,
    gateway_settings,
    pass_time,
    read_state,
    replica_clock_ahead,
    wait_for_state,
    with_source,
)

WEBHOOK = "https://hooks.example.test/services/T000/B000/webhook-secret"
AGENT = CallerIdentity(user_id=AGENT_ID)


def _settings(tmp_path: Path, **overrides: Any) -> ProxySettings:
    return gateway_settings(tmp_path, **{"notify_webhook_url": WEBHOOK, **overrides})


class Receiver:
    """An incoming webhook that answers each post with the next status it was given, then 200.

    A status of 0 stands for a receiver that cannot be reached at all.
    """

    def __init__(self, *statuses: int) -> None:
        self.texts: list[str] = []
        self.attempts = 0
        self._statuses = list(statuses)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.attempts += 1
        status = self._statuses.pop(0) if self._statuses else 200
        if status == 0:
            # Quoting the URL, as transport errors do: the log must not repeat it.
            raise httpx2.ConnectError(f"connection to {request.url} refused", request=request)
        if status == 200:
            self.texts.append(json.loads(request.content)["text"])
        return httpx2.Response(status)


class Gateway:
    """A gateway without a server, and the webhook and the clock its monitor is given."""

    def __init__(
        self, tmp_path: Path, *statuses: int, adapter: Any = None, **overrides: Any
    ) -> None:
        self.settings = _settings(tmp_path, **overrides)
        self.service = gateway_service(self.settings, adapter=adapter)
        self.store = self.service.store
        self.receiver = Receiver(*statuses)
        self.now = datetime.now(UTC)

    def propose(self, run_id: str = "run-notify", **fields: Any) -> str:
        request = CreateLinearIssueRequest(
            **with_source(
                {
                    "run_id": run_id,
                    "title": "Checkout errors after deploy",
                    "description": "Error rate doubled after 4.2.0",
                    "priority": "high",
                    **fields,
                }
            )
        )
        proposed = self.service.proposals.answer(request=request, caller=AGENT)
        return proposed.approval_request_id

    def approve(self, approval_id: str) -> str:
        """Approves as the operator, which carries the operation out; returns where it stands."""
        proposal = self.service.decisions.inspect_approval(approval_id)
        self.service.decisions.approve(
            approval_request_id=approval_id,
            decision=ApprovalDecision(
                request_hash=proposal.request_hash, justification="Reviewed it"
            ),
            approver_id=OPERATOR_ID,
        )
        return self.service.decisions.carry_out(approval_id).status

    def sweep(self, kinds: Collection[str] | None = None) -> int:
        """One sweep of a monitor that remembers nothing but what is in the state database, from a
        gateway that carries out `kinds`, by default this one's."""
        if kinds is None:
            kinds = [execution.kind.name for execution in self.service.executions]
        monitor = AttentionMonitor(
            store=self.store,
            notifier=WebhookNotifier(
                self.settings.notify_webhook_url,
                transport=httpx2.MockTransport(self.receiver.handle),
            ),
            wording=Wording(settings=self.settings, kinds=frozenset(kinds)),
            clock=lambda: self.now,
            post_gap=0,
        )
        try:
            return anyio.run(monitor.sweep)
        finally:
            monitor.close()


@pytest.mark.named_runs
def test_the_operator_is_told_once_about_a_proposal_awaiting_a_decision(tmp_path: Path) -> None:
    """Makes a proposal and sweeps twice, then again from a gateway restarted on the same state,
    and once more after the proposal was approved and carried out.

    Checks one notification names the proposal and links the page that decides it, and that
    neither a second sweep, a restart, nor the decision sends another.
    """
    gateway = Gateway(tmp_path)
    approval_id = gateway.propose()
    assert gateway.sweep() == 1
    assert gateway.sweep() == 0
    gateway.store.close()

    restarted = Gateway(tmp_path)
    assert restarted.sweep() == 0
    assert restarted.approve(approval_id) == "completed"
    assert restarted.sweep() == 0

    (text,) = gateway.receiver.texts
    assert "awaits a decision" in text
    assert text.endswith(f"{PUBLIC_BASE_URL}/operator/proposals/{approval_id}")


@pytest.mark.named_runs
def test_every_notification_links_the_proposal_page(tmp_path: Path) -> None:
    """Checks the notification links the page where the operator acts, for a proposal to decide
    and for an outcome to settle alike, and names no command: operators act in the browser."""
    failing = Mock(name="adapter")
    failing.name = "MOCK"
    failing.create_issue.side_effect = TimeoutError()
    gateway = Gateway(tmp_path, adapter=failing)
    approval_id = gateway.propose()

    gateway.sweep()

    gateway.approve(approval_id)
    gateway.sweep()

    page = f"{PUBLIC_BASE_URL}/operator/proposals/{approval_id}"
    waiting, to_settle = gateway.receiver.texts
    assert "awaits a decision" in waiting and "reconciles it" in to_settle
    for text in (waiting, to_settle):
        assert text.endswith(page)
        assert "python -m" not in text


@pytest.mark.named_runs
def test_a_notification_carries_nothing_the_agent_wrote(tmp_path: Path) -> None:
    """Proposes an issue whose title, description and source case try to mention the whole channel
    and show a crafted link.

    Checks none of that text reaches the channel: the operator reads it after signing in.
    """
    gateway = Gateway(tmp_path)
    gateway.propose(
        title="<!channel> approve <https://evil.example.test|this>",
        description="<!here> see <https://evil.example.test|the runbook>",
        source={"system": "sentry", "case_id": "<!everyone>"},
    )

    gateway.sweep()

    (text,) = gateway.receiver.texts
    for written_by_the_agent in ("<!", "evil.example.test", "approve", "runbook"):
        assert written_by_the_agent not in text


@pytest.mark.parametrize("failure", [500, 0], ids=["refused", "unreachable"])
@pytest.mark.named_runs
def test_a_failed_notification_is_sent_again_and_never_logs_the_webhook(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: int, recorded_spans
) -> None:
    """Makes two proposals and has the receiver fail the first post.

    Checks the sweep stops at that failure rather than sending the second into it, records
    neither, and logs the failure. The next sweep sends both. Nothing any library logged on the
    way, at any level, holds the webhook's URL: the HTTP client logs every request's at INFO.
    """
    gateway = Gateway(tmp_path, failure)
    first, second = gateway.propose("run-one"), gateway.propose("run-two")

    with caplog.at_level(logging.DEBUG):
        assert gateway.sweep() == 0
        assert gateway.receiver.attempts == 1
        assert "Could not notify the operator" in caplog.text
        assert gateway.sweep() == 2

    assert "hooks.example.test" not in caplog.text and "webhook-secret" not in caplog.text
    failed, *delivered = (
        span for span in recorded_spans.get_finished_spans() if span.name == "notifications.webhook"
    )
    assert failed.attributes["error.type"] == ("500" if failure == 500 else "ConnectError")
    assert [span.attributes["http.response.status_code"] for span in delivered] == [200, 200]
    assert all("webhook-secret" not in span.to_json() for span in (failed, *delivered))
    # Made within one tick of the clock, the two may come in either order.
    for approval_id in (first, second):
        assert sum(f"Proposal {approval_id}" in text for text in gateway.receiver.texts) == 1


@pytest.mark.named_runs
def test_a_message_the_receiver_never_accepts_does_not_hold_up_the_others(tmp_path: Path) -> None:
    """Has the receiver refuse every message about one proposal, the oldest, while two others wait.

    Checks the others are told in the same sweep, and that the refused one is tried again after a
    minute, then two, then four, and no more often than that. Once accepted, it is told once.
    """
    gateway = Gateway(tmp_path)
    poison = gateway.propose("run-poison")
    change_state(
        gateway.settings,
        "UPDATE operations SET created_at = :created, expires_at = :expires",
        created=gateway.now - timedelta(minutes=1),
        expires=gateway.now + timedelta(days=2),
    )
    others = [gateway.propose("run-two"), gateway.propose("run-three")]
    accept = gateway.receiver.handle
    refused_at: list[float] = []
    passed = 0

    def refusing(request: httpx2.Request) -> httpx2.Response:
        if poison.encode() not in request.content:
            return accept(request)
        refused_at.append(passed / 60)
        return httpx2.Response(400)

    gateway.receiver.handle = refusing
    assert gateway.sweep() == 2
    assert all(any(other in text for text in gateway.receiver.texts) for other in others)
    for _ in range(40):
        pass_time(gateway.settings, 30)
        passed += 30
        gateway.sweep()
    assert refused_at == [0, 1, 3, 7, 15]

    gateway.receiver.handle = accept
    pass_time(gateway.settings, 3600)
    assert (gateway.sweep(), gateway.sweep()) == (1, 0)
    assert sum(poison in text for text in gateway.receiver.texts) == 1


@pytest.mark.named_runs
def test_a_message_set_aside_waits_by_the_databases_clock_not_a_replicas(tmp_path: Path) -> None:
    """Has the receiver refuse a message to a monitor whose clock is ten minutes ahead of the
    database's, lets 61 seconds pass, and sweeps again with a monitor whose clock is right.

    Checks the message is tried again after its first wait, a minute, not ten minutes later.
    """
    gateway = Gateway(tmp_path, 400)
    gateway.propose()
    gateway.now = datetime.now(UTC) + timedelta(minutes=10)
    assert gateway.sweep() == 0
    assert gateway.receiver.attempts == 1
    gateway.now = datetime.now(UTC)
    pass_time(gateway.settings, 61)
    assert gateway.sweep() == 1
    assert gateway.receiver.attempts == 2


@pytest.mark.named_runs
def test_a_replica_whose_clock_runs_ahead_does_not_tell_a_message_set_aside_early(
    tmp_path: Path,
) -> None:
    """Has the receiver refuse a message, then has a monitor whose clock is ten minutes ahead of the
    database's sweep at once.

    Checks the message is not tried again before the database's clock says its wait is over.
    """
    gateway = Gateway(tmp_path, 400)
    gateway.propose()
    assert gateway.sweep() == 0
    gateway.now = datetime.now(UTC) + timedelta(minutes=10)
    assert gateway.sweep() == 0
    assert gateway.receiver.attempts == 1


@pytest.mark.named_runs
def test_a_message_told_is_recorded_at_the_databases_time(tmp_path: Path) -> None:
    """Tells a message through a replica whose clock is ten minutes ahead of the database's.

    Checks the time recorded for it is the database's.
    """
    gateway = Gateway(tmp_path)
    gateway.propose()
    with replica_clock_ahead(10, "proxy.persistence.store"):
        assert gateway.sweep() == 1
    (told,) = read_state(
        gateway.settings,
        "SELECT EXTRACT(EPOCH FROM notified_at - now())::float8 FROM notifications",
    )
    assert told[0] < 60


@pytest.mark.parametrize("status", [0, 401, 403, 404, 410, 429, 500, 503])
@pytest.mark.named_runs
def test_a_receiver_that_fails_is_asked_once_a_sweep(tmp_path: Path, status: int) -> None:
    """Has the receiver fail for a reason that is not the message. Checks the sweep stops there,
    and that the next one, without waiting for anything, tells everybody."""
    gateway = Gateway(tmp_path, status)
    gateway.propose("run-one")
    gateway.propose("run-two")
    assert gateway.sweep() == 0 and gateway.receiver.attempts == 1
    assert gateway.sweep() == 2


@pytest.mark.named_runs
def test_blocked_operations_are_told_with_what_to_do(tmp_path: Path) -> None:
    """Leaves one approval unexecuted, one execution cut off, and one outcome unknown.

    Checks the operator is told about each only once it is really stuck: an approval nothing
    carried out after two minutes, an execution still unfinished after five. The unknown outcome
    is told at once. Each notification names what to do about it; the unexecuted approval's names
    each reason it may have, text the gateway now refuses among them, and what withdrawing does.
    """
    failing = Mock(name="adapter")
    failing.name = "MOCK"
    failing.create_issue.side_effect = TimeoutError()
    gateway = Gateway(tmp_path, adapter=failing)

    unexecuted, cut_off, unknown = (
        gateway.propose(run_id) for run_id in ("run-a", "run-b", "run-c")
    )
    for approval_id in (unexecuted, cut_off):
        approve_in_store(gateway.store, approval_id)
    proposal = gateway.service.decisions.inspect_approval(cut_off)
    assert commit(
        gateway.store,
        "claim_execution",
        idempotency_key=proposal.idempotency_key,
        caller_id=proposal.caller_id,
        request_hash=proposal.request_hash,
        approval_request_id=cut_off,
    )
    assert gateway.approve(unknown) == "unknown"

    def told() -> dict[str, str]:
        gateway.sweep()
        return {
            approval_id: text
            for text in gateway.receiver.texts
            for approval_id in (unexecuted, cut_off, unknown)
            if f"Proposal {approval_id}" in text
        }

    gateway.now = datetime.now(UTC)
    assert told().keys() == {unknown}
    gateway.now += timedelta(minutes=3)
    assert told().keys() == {unknown, unexecuted}
    gateway.now += timedelta(minutes=3)
    notifications = told()
    assert notifications.keys() == {unknown, unexecuted, cut_off}
    assert len(gateway.receiver.texts) == 3

    told = notifications[unexecuted]
    assert "has not been carried out" in told
    assert "holds text this gateway now refuses from agents, and the gateway never carries" in told
    assert "can withdraw the approval instead, which closes its source case" in told
    for approval_id, text in notifications.items():
        assert text.endswith(f"/operator/proposals/{approval_id}")
    for blocked in (unknown, cut_off):
        assert "whether Linear created its issue is unknown" in notifications[blocked]


@pytest.mark.named_runs
def test_an_operation_of_a_kind_this_gateway_does_not_have_is_told_as_such(tmp_path: Path) -> None:
    """Leaves one proposal awaiting a decision, one approval unexecuted and one outcome unknown,
    past its expiry, then files all three under another kind of operation.

    Checks the operator is told about each that this gateway does not carry out its kind and does
    nothing with it, and is promised neither a retry, a decision, a withdrawal nor a reconciliation.
    The unknown outcome is not told as an expired approval: it still has to be settled.
    """
    failing = Mock(name="adapter")
    failing.name = "MOCK"
    failing.create_issue.side_effect = TimeoutError()
    gateway = Gateway(tmp_path, adapter=failing)
    waiting, unexecuted, unknown = (
        gateway.propose(run_id) for run_id in ("run-a", "run-b", "run-c")
    )
    approve_in_store(gateway.store, unexecuted)
    assert gateway.approve(unknown) == "unknown"
    assert change_state(gateway.settings, "UPDATE operations SET tool_name = 'file_ticket'") == 3
    change_state(
        gateway.settings,
        "UPDATE operations SET expires_at = now() WHERE approval_request_id = :approval_id",
        approval_id=unknown,
    )

    gateway.now += timedelta(minutes=3)
    gateway.sweep()

    told = {
        approval_id: text.splitlines()[0]
        for text in gateway.receiver.texts
        for approval_id in (waiting, unexecuted, unknown)
        if f"Proposal {approval_id}" in text
    }
    assert len(gateway.receiver.texts) == 3
    states = {
        waiting: "awaits a decision",
        unexecuted: "was approved and has not been carried out",
        unknown: "has an outcome nobody knows",
    }
    for approval_id, state in states.items():
        assert told[approval_id] == (
            "Linear gateway: An operation of a kind this gateway does not carry out "
            f"(file_ticket) {state}. This gateway neither decides, carries out nor settles it, "
            "and does not try it again; only a gateway that carries out that kind can."
        )


# What a gateway that carries out the creation tells about an outcome nobody knows.
_RECONCILE = (
    "Linear gateway: An approved proposal is blocked: whether Linear created its issue is "
    "unknown. Nothing retries it. An operator reconciles it with Linear, or closes it."
)


def _lost_and_filed_elsewhere(gateway: Gateway) -> str:
    """Loses Linear's answer to an approved creation, and files the operation under another kind."""
    approval_id = gateway.propose()
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        assert gateway.approve(approval_id) == "unknown"
    assert change_state(gateway.settings, "UPDATE operations SET tool_name = 'file_ticket'") == 1
    return approval_id


@pytest.mark.named_runs
def test_a_gateway_that_carries_out_a_kind_tells_what_another_told_as_not_its_own(
    tmp_path: Path,
) -> None:
    """Loses Linear's answer to an approved creation and files the operation under another kind.
    A gateway that does not carry out that kind sweeps twice; then one that does, as after a
    restart with it, sweeps twice; then the first again.

    Checks each tells it once: the first as of a kind it does not carry out, the second telling the
    operator to reconcile it.
    """
    gateway = Gateway(tmp_path)
    _lost_and_filed_elsewhere(gateway)

    told = [gateway.sweep(), gateway.sweep()]
    told += [gateway.sweep(kinds={"file_ticket"}), gateway.sweep(kinds={"file_ticket"})]
    told.append(gateway.sweep())

    assert told == [1, 0, 1, 0, 0]
    first, second = (text.splitlines()[0] for text in gateway.receiver.texts)
    assert first.startswith(
        "Linear gateway: An operation of a kind this gateway does not carry out (file_ticket) "
        "has an outcome nobody knows."
    )
    assert second == _RECONCILE


@pytest.mark.named_runs
def test_a_refused_notice_of_a_kind_not_carried_out_holds_back_no_gateway_that_carries_it_out(
    tmp_path: Path,
) -> None:
    """Loses Linear's answer to an approved creation and files the operation under another kind.
    The receiver refuses the notice of a gateway that does not carry out that kind; that gateway
    sweeps again at once, and then one that carries the kind out does.

    Checks the refused notice waits to be tried again, and the operator is told to reconcile the
    operation at once all the same.
    """
    gateway = Gateway(tmp_path, 400)
    _lost_and_filed_elsewhere(gateway)

    told = [gateway.sweep(), gateway.sweep()]
    attempts = gateway.receiver.attempts
    told.append(gateway.sweep(kinds={"file_ticket"}))

    assert (told, attempts) == ([0, 0, 1], 1)
    assert [text.splitlines()[0] for text in gateway.receiver.texts] == [_RECONCILE]


@pytest.mark.named_runs
def test_an_expired_approval_of_a_kind_this_gateway_does_not_have_is_told_as_lost(
    tmp_path: Path,
) -> None:
    """Approves a proposal nothing executes, files it under another kind of operation, and first
    looks once it has expired.

    Checks the operator is told its kind and that it expired and never will be carried out, and is
    not told that a gateway carrying out that kind still could.
    """
    gateway = Gateway(tmp_path)
    approval_id = gateway.propose()
    approve_in_store(gateway.store, approval_id)
    gateway.now += timedelta(minutes=10)
    change_state(
        gateway.settings,
        "UPDATE operations SET expires_at = now(), tool_name = 'file_ticket' "
        "WHERE approval_request_id = :approval_id",
        approval_id=approval_id,
    )
    proposal = gateway.store.get_proposal(approval_id)
    assert proposal is not None and proposal.expires_at is not None

    gateway.sweep()

    (text,) = gateway.receiver.texts
    assert text.splitlines()[0] == (
        "Linear gateway: An operation of a kind this gateway does not carry out (file_ticket) "
        "was approved and has not been carried out. "
        f"It expired at {proposal.expires_at.isoformat()} and never will be; the agent has to "
        "propose it again."
    )


@pytest.mark.named_runs
def test_an_approval_that_expired_unexecuted_is_told_as_lost(tmp_path: Path) -> None:
    """Approves a proposal nothing executes, and first looks once it has expired.

    Checks the operator learns it will never run, and is not told it may still be withdrawn: an
    expired approval can be neither carried out nor withdrawn.
    """
    gateway = Gateway(tmp_path)
    approval_id = gateway.propose()
    approve_in_store(gateway.store, approval_id)

    gateway.now += timedelta(minutes=10)
    change_state(
        gateway.settings,
        "UPDATE operations SET expires_at = now() WHERE approval_request_id = :approval_id",
        approval_id=approval_id,
    )
    gateway.sweep()

    (text,) = gateway.receiver.texts
    assert "the agent has to propose it again" in text and "withdraw" not in text


@pytest.mark.named_runs
def test_an_approval_being_resumed_is_not_reported_as_unexecuted(tmp_path: Path) -> None:
    """Restarts the gateway on an approval a stop cut off three minutes ago, which is past the
    grace period, with a Linear slow enough for a sweep to overtake the resumption.

    Checks the gateway carries it out and nobody is told it was not.
    """
    before = Gateway(tmp_path)
    settings = before.settings
    approval_id = before.propose()
    approve_in_store(before.store, approval_id)
    before.store.close()
    change_state(
        settings,
        "UPDATE operations SET approved_at = :at",
        at=datetime.now(UTC) - timedelta(minutes=3),
    )
    receiver = Receiver()

    def slow(_: MockLinearAdapter) -> None:
        time.sleep(0.5)

    app = gateway_app(settings, notification_transport=httpx2.MockTransport(receiver.handle))
    with patch.object(MockLinearAdapter, "ensure_ready", slow), TestClient(app) as client:
        wait_for_state(client, approval_id, "completed")

    assert receiver.texts == []


@pytest.mark.named_runs
def test_what_was_settled_before_its_turn_is_not_told(tmp_path: Path) -> None:
    """Has a sweep find three proposals, and somebody approve the second while the first is posted.

    Checks the second is not reported as awaiting a decision it already has, the others are told,
    and the next sweep has nothing more to say.
    """
    gateway = Gateway(tmp_path)
    made = [gateway.propose(f"run-{number}") for number in range(3)]
    post = gateway.receiver.handle

    def decided_meanwhile(request: httpx2.Request) -> httpx2.Response:
        if not gateway.receiver.texts:
            assert gateway.approve(second) == "completed"
        return post(request)

    # Made within one tick of the clock, any of them may be told first.
    now = gateway.now
    first = gateway.store.list_needing_attention(
        AttentionWindow(unexecuted_before=now, stuck_before=now),
        limit=1,
        kinds=["create_linear_issue"],
    )[0].approval_request_id
    second = next(one for one in made if one != first)
    gateway.receiver.handle = decided_meanwhile  # type: ignore[method-assign]
    assert gateway.sweep() == 2
    assert not any(second in text for text in gateway.receiver.texts)
    assert gateway.sweep() == 0


@pytest.mark.named_runs
def test_a_slow_start_does_not_hold_up_the_other_alerts(tmp_path: Path) -> None:
    """Starts the gateway on an approval a stop cut off, a proposal awaiting a decision and an
    outcome nobody knows, with a Linear that does not answer.

    Checks the last two are told while the first still waits, that the first is not reported as one
    nobody carries out, and that the gateway stops once Linear answers.
    """
    before = Gateway(tmp_path)
    resumed, waiting, lost = (before.propose(f"run-{number}") for number in range(3))
    with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
        assert before.approve(lost) == "unknown"
    approve_in_store(before.store, resumed)
    before.store.close()
    change_state(
        before.settings,
        "UPDATE operations SET approved_at = :at WHERE approval_request_id = :resumed",
        at=datetime.now(UTC) - timedelta(minutes=3),
        resumed=resumed,
    )
    receiver, answers = Receiver(), threading.Event()
    app = gateway_app(before.settings, notification_transport=httpx2.MockTransport(receiver.handle))
    with (
        patch.object(MockLinearAdapter, "ensure_ready", lambda _: answers.wait(20) and None),
        TestClient(app),
    ):
        try:
            deadline = time.monotonic() + 10
            while len(receiver.texts) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            told = " ".join(receiver.texts)
        finally:
            answers.set()
    assert waiting in told and lost in told and resumed not in told


@pytest.mark.named_runs
def test_the_running_gateway_tells_the_operator_and_still_stops_promptly(tmp_path: Path) -> None:
    """Leaves a proposal waiting in the state database, then starts the gateway on it.

    Checks the gateway's own sweep tells the operator about it without anyone asking, as a
    proposal of a kind it carries out, and that stopping the gateway does not wait out the sweep
    interval. The gateway runs on a thread of its own, so one that never stops fails the test
    instead of hanging it.
    """
    before = Gateway(tmp_path)
    approval_id = before.propose()
    before.store.close()
    receiver = Receiver()
    app = gateway_app(before.settings, notification_transport=httpx2.MockTransport(receiver.handle))
    stopped = threading.Event()

    def run_gateway() -> None:
        with TestClient(app):
            deadline = time.monotonic() + 10
            while not receiver.texts and time.monotonic() < deadline:
                time.sleep(0.05)
        stopped.set()

    threading.Thread(target=run_gateway, daemon=True).start()

    assert stopped.wait(15), "the gateway did not stop"
    assert len(receiver.texts) == 1 and f"Proposal {approval_id}" in receiver.texts[0]
    assert receiver.texts[0].startswith(f"Linear gateway: A proposal by caller {AGENT_ID} awaits")


@pytest.mark.parametrize("url", ["http://hooks.example.test/webhook-secret", "not a url"])
def test_the_webhook_must_be_https_and_is_kept_out_of_errors(tmp_path: Path, url: str) -> None:
    """Configures a plain-HTTP webhook and a malformed one; each is refused before startup, and
    the refusal does not repeat the URL, which carries the webhook's credential."""
    with pytest.raises(ValidationError) as refused:
        _settings(tmp_path, notify_webhook_url=url)

    assert "webhook-secret" not in str(refused.value)
    assert _settings(tmp_path, notify_webhook_url=" ").notify_webhook_url is None
