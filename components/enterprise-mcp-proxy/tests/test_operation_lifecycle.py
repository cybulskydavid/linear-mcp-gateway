"""One operation from an agent's proposal to its result, including a result nobody saw.

The gateway runs with its real Linear adapter. Linear is simulated at the network: it keeps the
issues it is sent, and can lose an answer after keeping one. This shows what the gateway does with
such a Linear, and not that the real one behaves this way.

The agent works as one in production does: it starts its run with `read_policy`, and the gateway
refuses any run it did not start.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from support.gateway_helpers import (
    OPERATOR_ID,
    TEAM_ID,
    FakeKeycloak,
    agent_client,
    call_tool,
    create_issue,
    decide,
    form_fields,
    gateway_app,
    gateway_settings,
    outcome,
    propose,
    reconcile,
    sign_in,
    stored,
)
from support.simulated_linear import SimulatedLinear, graphql_data, lost_answer

TEAM = TEAM_ID
PROPOSAL = {
    "title": "Checkout fails after 4.2.0",
    # A list and a bare URL, which Linear reformats when it stores them.
    "description": (
        "Checkout fails since the deploy.\n\n- error rate: 12%\n* owner: none yet\n\n"
        "https://status.example.com/incidents/1"
    ),
    "priority": "high",
    "source": {"system": "sentry", "case_id": "CHECKOUT-42@4.2.0"},
}


def _start_run(agent: TestClient) -> dict[str, Any]:
    """Reads the policy as the agent's first step, and returns the proposal under the run that
    read started."""
    return {**PROPOSAL, "run_id": call_tool(agent, "read_policy", {})["run_id"]}


def _wrong_uuid(request: httpx2.Request, issue: dict[str, Any]) -> httpx2.Response:
    """The issue is created, and the answer names another id."""
    other = issue | {"id": "00000000-0000-4000-8000-000000000002"}
    return graphql_data({"issueCreate": {"success": True, "issue": other}})


def _null_creation(request: httpx2.Request, issue: dict[str, Any]) -> httpx2.Response:
    """The issue is created, and the answer says nothing of it."""
    return graphql_data({"issueCreate": None})


_FAILURES = {"lost-answer": lost_answer, "wrong-uuid": _wrong_uuid, "null-creation": _null_creation}


def test_an_operator_who_only_signs_in_settles_a_lost_answer_on_the_page(tmp_path: Path) -> None:
    """Runs the gateway as an organization with Keycloak sign-in does, and loses Linear's answer
    to an approved creation.

    Checks the person on call can go the whole way in the browser: the page shows where the issue
    would be created before they approve, the queue then lists the operation to settle, a form that
    is not theirs is refused, and their own closes it under their name, showing what somebody
    changed in the issue meanwhile. Linear was sent one creation.
    """
    linear = SimulatedLinear(prefix="OPS")
    linear.reply_to_creation = lost_answer
    realm = FakeKeycloak()
    adapter = linear.adapter(TEAM)
    settings = gateway_settings(tmp_path)
    app = gateway_app(settings, adapter=adapter, realm=realm)

    with agent_client(settings, app=app) as client:
        proposal = _start_run(client)
        approval_id = propose(client, **proposal)
        page = f"/operator/proposals/{approval_id}"
        landing = client.get(f"/approvals/{approval_id}/pending").text
        assert page in landing and "operator_cli" not in landing

        sign_in(client, realm.subject, realm=realm, preferred_username="alice")
        shown = client.get(page).text
        assert f"Linear, team {TEAM}" in shown
        decided = client.post(
            page,
            data={**form_fields(shown), "decision": "approve", "justification": "Customer impact"},
        )
        assert "unknown" in decided.text and "operator page" in decided.text

        assert "Operations to settle" in client.get("/operator").text
        linear.issues[0]["priority"] = 1
        forged = client.post(f"{page}/reconcile", data={"csrf": "not-the-session's"})
        assert forged.status_code == 403
        settled = client.post(
            f"{page}/reconcile", data={"csrf": form_fields(client.get(page).text)["csrf"]}
        )
        assert "OPS-1" in settled.text and "priority: approved high, now urgent" in settled.text
        assert "Operations to settle" not in client.get("/operator").text

        assert create_issue(client, **proposal)["issue"]["issue_id"] == "OPS-1"
        trail = client.get(f"/trace/{proposal['run_id']}").json()["events"]

    assert linear.creations == 1
    reconciled = next(e for e in trail if e["event_type"].endswith(".reconciled"))["details"]
    assert reconciled["approver_id"].startswith("oidc:")
    assert reconciled["approver_id"].endswith(realm.subject)
    assert reconciled["approver_name"] == "alice"
    assert reconciled["differences"] == "priority: approved high, now urgent"


@pytest.mark.parametrize("failure", ["lost-answer", "wrong-uuid", "null-creation"])
def test_an_uncertain_creation_is_settled_without_a_second_issue(
    tmp_path: Path, failure: str
) -> None:
    """Follows an incident whose Linear response disappears or cannot confirm creation.

    1. The agent starts its run by reading the policy, and proposes an issue over MCP; Linear is
       not called.
    2. The operator reads the exact text and approves it.
    3. Linear keeps the issue but the gateway cannot confirm it. The operation stays `unknown`, and
       the gateway refuses the agent's retry.
    4. The operator reconciles without naming an issue. The gateway finds it by the id it had given
       it, and the agent's next retry gets that issue.

    Checks Linear was sent one creation in all, and the audit trail tells the same story.
    """
    linear = SimulatedLinear(prefix="OPS")
    linear.reply_to_creation = _FAILURES[failure]
    adapter = linear.adapter(TEAM)
    settings = gateway_settings(tmp_path)

    with agent_client(settings, app=gateway_app(settings, adapter=adapter)) as agent:
        proposal = _start_run(agent)
        proposed = call_tool(agent, "create_linear_issue", proposal)
        assert proposed["status"] == "input_required"
        assert linear.creations == 0
        approval_id = proposed["approval_request_id"]

        shown = stored(agent, approval_id).request
        # Stored on Linear's scale, which is what Linear is sent.
        assert {field: shown[field] for field in proposal} == {**proposal, "priority": 2}
        decided = decide(agent, approval_id, justification="Customer impact")
        assert outcome(decided) == "unknown"
        assert linear.creations == 1

        call_tool(agent, "create_linear_issue", proposal, error="outcome is unknown")
        assert linear.creations == 1

        reconciled = reconcile(agent, approval_id)
        assert "The operation created OPS-1, and is closed." in reconciled.text
        assert "Changed since it was approved" not in reconciled.text
        settled = call_tool(agent, "create_linear_issue", proposal)
        assert settled["idempotent_replay"] is True
        assert settled["issue"]["issue_id"] == "OPS-1"
        trail = agent.get(f"/trace/{proposal['run_id']}").json()["events"]

    assert linear.creations == 1
    assert [event["event_type"].removeprefix("tool.create_linear_issue.") for event in trail] == [
        "policy.read",
        "approval_required",
        "approved",
        "unknown",
        "reconciled",
        "idempotent_replay",
    ]
    assert trail[2]["details"]["approver_id"] == OPERATOR_ID
