"""The operator's side: the queue, approving, rejecting and withdrawing."""

from __future__ import annotations

import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from proxy.identity.persons import person_name
from proxy.integrations.linear.models import AdapterIssue
from proxy.persistence import OperationState
from support.fake_keycloak import ISSUER, PUBLIC_BASE_URL
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    AGENT_ID,
    OPERATOR_ID,
    SOURCE_CASE,
    agent_client,
    approve_without_executing,
    call_tool,
    change_state,
    commit,
    create_issue,
    decide,
    expire_all_proposals,
    for_source,
    gateway_service,
    gateway_settings,
    gateway_store,
    operator_approve,
    outcome,
    proposal_payload,
    propose,
    service_of,
    sign_in,
    stored,
    wait_for_state,
)


@pytest.mark.named_runs
def test_operator_decision_is_bound_expiring_and_single_use(client, tmp_path):
    """Checks the operator's decision from three sides.

    A decision against the wrong request hash is refused (409), a second decision on an already
    approved proposal is refused (409), and once the proposal expires an approval nothing executed
    can no longer be used to create the issue.
    """
    approval_id = create_issue(client)["approval_request_id"]
    assert decide(client, approval_id, request_hash="0" * 64).status_code == 409
    approve_without_executing(tmp_path, approval_id)
    assert decide(client, approval_id, justification="Reuse").status_code == 409
    expire_all_proposals(tmp_path)
    create_issue(client, approval_id, error="approval expired")


@pytest.mark.named_runs
def test_a_justification_that_holds_what_nobody_sees_is_not_recorded(client: TestClient) -> None:
    """Approves a proposal with a justification pasted with a zero-width space inside it.

    Checks the decision is refused with what to do about it, and the proposal still waits.
    """
    approval_id = propose(client)
    refused = decide(client, approval_id, justification="Checked\u200b against SLA")

    assert refused.status_code == 422
    assert "invisible ones, such as a zero-width space or a soft hyphen" in refused.text
    assert stored(client, approval_id).state.value == "pending_approval"


@pytest.mark.named_runs
def test_each_decision_is_recorded_under_the_operator_who_made_it(client: TestClient) -> None:
    """Has alice approve one proposal and bob reject another, each signed in as themselves.

    Checks the audit trail names alice for her decision and bob for his: the identity comes from
    the sign-in the realm vouched for, not from configuration or the form.
    """
    first, second = (propose(client, run_id=run_id) for run_id in ("run-1", "run-2"))

    assert decide(client, first, "alice").status_code == 200
    assert decide(client, second, "bob", reject=True).status_code == 200

    approved = next(
        event
        for event in client.get("/trace/run-1").json()["events"]
        if event["event_type"] == "tool.create_linear_issue.approved"
    )
    rejected = client.get("/trace/run-2").json()["events"][-1]
    assert approved["details"]["approver_id"] == person_name("oidc", ISSUER, "alice")
    assert approved["details"]["approver_name"] == "alice"
    assert rejected["event_type"] == "tool.create_linear_issue.rejected"
    assert rejected["details"]["approver_id"] == person_name("oidc", ISSUER, "bob")


@pytest.mark.named_runs
def test_a_rejection_is_final(client: TestClient) -> None:
    """Proposes a creation, rejects it on its page, then has the agent retry.

    Checks that the retry, with or without the approval reference, returns `rejected` naming the
    operator and the reason, that the adapter is never called, that the rejection cannot be
    turned into an approval afterwards, and that a changed request is a fresh proposal.
    """
    approval_id = propose(client)
    rejected = decide(client, approval_id, reject=True, justification="Duplicate of an open issue")
    assert rejected.status_code == 200

    retry = {**proposal_payload(), "approval": {"approval_request_id": approval_id}}
    for arguments in (retry, proposal_payload()):
        refused = call_tool(client, "create_linear_issue", arguments)
        assert refused["status"] == "rejected"
        assert refused["rejected_by"] == OPERATOR_ID
        assert refused["justification"] == "Duplicate of an open issue"
        assert refused["adapter_called"] is False

    assert decide(client, approval_id).status_code == 409
    events = [event["event_type"] for event in client.get("/trace/run-safety").json()["events"]]
    assert "tool.create_linear_issue.rejected" in events
    assert "tool.create_linear_issue.executed" not in events

    changed = create_issue(client, title="Safety test, reworded")
    assert changed["status"] == "input_required"


@pytest.mark.named_runs
def test_the_operator_queue_lists_only_what_can_still_be_decided(
    client: TestClient, tmp_path: Path
) -> None:
    """Leaves one proposal to expire, approves one, and keeps two waiting, one for a source case.

    Checks the queue lists exactly the two still open to a decision, oldest first, with the source
    case where there is one; that `limit` bounds a page; and that the queue page shows the same.
    """
    expired = propose(client, run_id="run-0")
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET expires_at = '2000-01-01T00:00:00+00:00' "
        "WHERE approval_request_id = :expired",
        expired=expired,
    )
    approved = propose(client, run_id="run-1")
    operator_approve(client, approved)
    older = propose(client, run_id="run-2")
    newer = call_tool(client, "create_linear_issue", for_source("run-3", "Checkout failing"))

    decisions = service_of(client).decisions
    queue = decisions.pending_proposals(limit=50, after=None).proposals
    assert [entry.approval_request_id for entry in queue] == [
        older,
        newer["approval_request_id"],
    ]
    assert queue[0].run_id == "run-2" and queue[0].source.system == "test"
    assert queue[1].source.model_dump() == SOURCE_CASE and queue[1].title == "Checkout failing"
    assert len(decisions.pending_proposals(limit=1, after=None).proposals) == 1

    page = client.get("/operator").text
    assert older in page and newer["approval_request_id"] in page
    assert expired not in page and "sentry:PAY-123@4.2.0" in page


@pytest.mark.named_runs
def test_a_decision_does_not_wait_for_a_place_at_linear(tmp_path: Path) -> None:
    """Takes the only place among the calls that can reach Linear with a search that does not
    return, and approves a proposal.

    Checks the approval is recorded while the search still hangs, so it cannot expire in the queue,
    and is carried out once the place is free. A rejection, which never needs Linear, answers at
    once.
    """
    searching, release = Event(), Event()

    def hanging(self: MockLinearAdapter, *, query: str, limit: int) -> list[AdapterIssue]:
        searching.set()
        release.wait(20)
        return []

    with (
        patch("proxy.server.ADAPTER_CONCURRENCY", 1),
        patch.object(MockLinearAdapter, "search_issues", hanging),
        agent_client(gateway_settings(tmp_path)) as client,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first, second = (propose(client, run_id=run_id) for run_id in ("run-a", "run-b"))
        search = {"run_id": "run-search", "query": "checkout"}
        hung = pool.submit(call_tool, client, "search_linear_issues", search)
        try:
            assert searching.wait(10)
            # An agent can still propose: that needs nothing from Linear either.
            proposed = pool.submit(propose, client, run_id="run-c").result(10)
            assert proposed not in (first, second)
            sign_in(client)
            approval = pool.submit(decide, client, first)
            wait_for_state(client, first, "approved")
            assert not approval.done()
            rejected = decide(client, second, reject=True)
            assert rejected.status_code == 200
        finally:
            release.set()
        assert outcome(approval.result(10)) == "completed"
        assert hung.result(10)["issues"] == []


@pytest.mark.named_runs
def test_the_queue_continues_where_a_page_ended(tmp_path: Path) -> None:
    """Leaves seven proposals waiting and reads the queue three at a time, deciding the last one of
    the first page before reading on.

    Checks every proposal is seen once and in order, that the cursor survives the decision on the
    proposal it names, that the queue page leads through every page the same way, and that text
    which is no cursor leads back to the first page.
    """
    with (
        patch("proxy.interfaces.operator_web.PENDING_QUEUE_DEFAULT", 3),
        agent_client(gateway_settings(tmp_path)) as client,
    ):
        made = [propose(client, run_id=f"run-{number}") for number in range(7)]
        # Made within one tick of the clock, only their ids tell them apart.
        change_state(
            gateway_settings(tmp_path),
            "UPDATE operations SET created_at = :now",
            now=datetime.now(UTC),
        )
        decisions = service_of(client).decisions
        everything = decisions.pending_proposals(limit=200, after=None).proposals
        order = [p.approval_request_id for p in everything]
        assert sorted(order) == sorted(made)

        page = decisions.pending_proposals(limit=3, after=None)
        seen = [p.approval_request_id for p in page.proposals]
        assert len(seen) == 3
        decide(client, seen[-1], reject=True)
        while page.next_after is not None:
            page = decisions.pending_proposals(limit=3, after=page.next_after)
            seen += [p.approval_request_id for p in page.proposals]
        assert seen == order

        listed, path = [], "/operator"
        while path:
            shown = client.get(path).text
            listed += [approval_id for approval_id in order if approval_id in shown]
            more = re.search(r'href="(/operator\?after=[^"]+)">Next page', shown)
            path = more[1] if more else None
        assert listed == [approval_id for approval_id in order if approval_id != seen[2]]

        for nonsense in ("x", "not-a-cursor", "MjAyNg", "w7_Dvw"):
            refused = client.get("/operator", params={"after": nonsense}, follow_redirects=False)
            assert refused.status_code == 303 and refused.headers["location"] == "/operator"


@pytest.mark.parametrize(
    "approved,said",
    [(False, "Expired before anyone decided it"), (True, "expired before it was carried out")],
)
@pytest.mark.named_runs
def test_an_expired_proposal_is_not_shown_as_waiting(
    client: TestClient, tmp_path: Path, approved: bool, said: str
) -> None:
    """Lets a proposal expire undecided, and an approval expire before anything executed it.

    Checks each is reported as `expired` with what that means, although its stored state is what it
    was.
    """
    approval_id = propose(client)
    if approved:
        approve_without_executing(tmp_path, approval_id)
    expire_all_proposals(tmp_path)

    kept = stored(client, approval_id)
    assert kept.state.value == ("approved" if approved else "pending_approval")
    assert kept.status == "expired"
    outcome = gateway_service(gateway_settings(tmp_path)).decisions.approval_status(approval_id)
    assert outcome.status == "expired" and said in outcome.message


@pytest.mark.named_runs
def test_pending_approval_page_reveals_nothing_and_needs_no_credential(client: TestClient) -> None:
    """Fetches the pending-approval page anonymously for a real and an unknown approval id.

    Both return the same plain-text body apart from the id, naming the operator's page without the
    proposal's title. A malformed id gets 422, and the operator's page itself still sends a request
    with no session to the sign-in. The URL-mode elicitation lands here: it may point at the
    operator, never act for them.
    """
    challenge = create_issue(client)
    approval_id = challenge["approval_request_id"]
    anonymous = TestClient(client.app)

    page = anonymous.get(f"/approvals/{approval_id}/pending")
    unknown = anonymous.get(f"/approvals/{uuid.uuid4()}/pending")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/plain")
    assert f"{PUBLIC_BASE_URL}/operator/proposals/{approval_id}" in page.text
    assert proposal_payload()["title"] not in page.text
    # Same shape whether or not the proposal exists, so the page is not an existence oracle.
    assert unknown.status_code == 200
    assert unknown.text.replace(unknown.url.path.split("/")[2], approval_id) == page.text
    assert anonymous.get("/approvals/not-a-uuid/pending").status_code == 422
    operator_page = anonymous.get(f"/operator/proposals/{approval_id}", follow_redirects=False)
    assert operator_page.headers["location"] == (
        f"/operator/login?next=/operator/proposals/{approval_id}"
    )


@pytest.mark.named_runs
def test_an_operator_can_withdraw_an_approval_nothing_has_acted_on(
    client: TestClient, tmp_path: Path
) -> None:
    """Leaves a proposal approved but not yet executed, as a stop between the two would, then
    rejects it.

    Checks the retry, carrying the approval reference, returns `rejected` with the withdrawing
    operator's reason and executes nothing; that the audit event says an approval was withdrawn;
    and that the summary counts the proposal as rejected.
    """
    proposal = create_issue(client)
    approval_id = proposal["approval_request_id"]
    approve_without_executing(tmp_path, approval_id)
    assert decide(client, approval_id, reject=True).status_code == 200

    retry = {**proposal_payload(), "approval": {"approval_request_id": approval_id}}
    refused = call_tool(client, "create_linear_issue", retry)
    assert refused["status"] == "rejected"
    assert refused["justification"] == "Checked against SLA"

    events = client.get("/trace/run-safety").json()["events"]
    assert "tool.create_linear_issue.executed" not in [event["event_type"] for event in events]
    withdrawal = next(
        event for event in events if event["event_type"] == "tool.create_linear_issue.rejected"
    )
    assert withdrawal["details"]["withdrew_approval"] == "true"

    since = datetime.now(UTC) - timedelta(days=1)
    summary = service_of(client).decisions.decision_summary(since=since, kind="create_linear_issue")
    assert (summary.approved, summary.rejected) == (0, 1)


def test_an_approval_is_either_withdrawn_or_executed_never_both(tmp_path: Path) -> None:
    """Approves two proposals in the store. For one, claims execution and then tries to withdraw;
    for the other, withdraws and then tries to claim.

    Checks the second step fails in both orders: once execution has claimed an approval it can no
    longer be withdrawn, and a withdrawn approval can no longer be claimed.
    """
    store = gateway_store(gateway_settings(tmp_path))
    decision = {"approver_id": "operator", "justification": "Reviewed"}
    for key in ("claimed-first", "withdrawn-first"):
        commit(
            store,
            "reserve_proposal",
            idempotency_key=key,
            approval_request_id=f"approval-{key}",
            caller_id=AGENT_ID,
            request_hash=f"hash-{key}",
            request_payload={},
            lifetime=timedelta(minutes=5),
            tool_name="create_linear_issue",
            target_id=f"issue-{key}",
        )
        assert commit(
            store,
            "approve_proposal",
            approval_request_id=f"approval-{key}",
            request_hash=f"hash-{key}",
            **decision,
        )

    def claim(key: str) -> bool:
        return commit(
            store,
            "claim_execution",
            idempotency_key=key,
            caller_id=AGENT_ID,
            request_hash=f"hash-{key}",
            approval_request_id=f"approval-{key}",
        )

    def withdraw(key: str) -> OperationState | None:
        return commit(
            store,
            "reject_proposal",
            approval_request_id=f"approval-{key}",
            request_hash=f"hash-{key}",
            **decision,
        )

    assert claim("claimed-first")
    assert withdraw("claimed-first") is None
    assert store.get_operation("claimed-first").state == "executing"

    assert withdraw("withdrawn-first") is OperationState.approved
    assert not claim("withdrawn-first")
    assert store.get_operation("withdrawn-first").state == "rejected"
    store.close()
