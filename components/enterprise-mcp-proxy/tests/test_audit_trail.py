"""The audit trail: what it records, who may read it, and how it is paged."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from support.gateway_helpers import (
    AGENT_ID,
    OPERATOR_ID,
    TEAM_ID,
    add_event,
    as_agent,
    call_tool,
    correlation,
    create_issue,
    gateway_settings,
    gateway_store,
    operator_approve,
    read_state,
    rpc,
)


@pytest.mark.named_runs
def test_trace_endpoint_includes_key_governance_events(client: TestClient) -> None:
    """Performs a policy read, a bounded search and an approved creation under one run id.

    Checks the search honours its limit and that the trace endpoint reports the policy read, the
    search, the approval requirement and the execution.
    """
    payload = {
        "run_id": "run-trace",
        "title": "P1 escalation for payments",
        "description": "Enterprise customers unable to complete payments.",
        "priority": "urgent",
        "source": {"system": "pagerduty", "case_id": "PAY-OUTAGE-7"},
    }

    call_tool(client, "read_policy", {"run_id": payload["run_id"]})
    search = call_tool(
        client,
        "search_linear_issues",
        {
            "run_id": payload["run_id"],
            "query": "payments outage",
            "limit": 2,
        },
    )
    assert len(search["issues"]) == 2

    first = call_tool(client, "create_linear_issue", payload)
    approval = {
        "approval_request_id": first["approval_request_id"],
    }
    operator_approve(client, first["approval_request_id"])
    call_tool(client, "create_linear_issue", {**payload, "approval": approval})

    trace = client.get(f"/trace/{payload['run_id']}", headers=as_agent())

    assert trace.status_code == 200
    event_types = [event["event_type"] for event in trace.json()["events"]]
    assert "policy.read" in event_types
    assert "tool.search_linear_issues" in event_types
    assert "tool.create_linear_issue.approval_required" in event_types
    assert "tool.create_linear_issue.executed" in event_types


@pytest.mark.named_runs
def test_audit_trail_tool_matches_the_endpoint_and_records_protocol_versions(
    client: TestClient,
) -> None:
    """Proposes and approves a creation, then reads the run through `read_audit_trail` and
    `GET /trace/{run_id}`.

    Checks both return the same events, that events caused by MCP calls carry the protocol
    version the request declared, and that the operator's REST decision carries none.
    """
    challenge = create_issue(client)
    operator_approve(client, challenge["approval_request_id"])

    from_tool = call_tool(client, "read_audit_trail", {"run_id": "run-safety"})
    from_endpoint = client.get("/trace/run-safety").json()

    assert from_tool == from_endpoint
    by_type = {event["event_type"]: event["details"] for event in from_tool["events"]}
    negotiated = client.headers["MCP-Protocol-Version"]
    assert by_type["tool.create_linear_issue.approval_required"]["protocol_version"] == negotiated
    assert "protocol_version" not in by_type["tool.create_linear_issue.approved"]


@pytest.mark.named_runs
def test_audit_trail_hides_events_another_caller_caused(client: TestClient, tmp_path: Path) -> None:
    """Writes an event for a different caller into a run this caller also used, then reads the run
    through `read_audit_trail` and `GET /trace/{run_id}`.

    Both return only this caller's event. Run ids are caller-supplied and guessable, and the
    events carry the operator's justification, so naming someone else's run must reveal nothing.
    """
    call_tool(client, "read_policy", {"run_id": "run-safety"})
    add_event(
        gateway_store(gateway_settings(tmp_path)),
        "run-safety",
        "policy.read",
        caller_id="another-caller",
        uri="support://policies/ticket_routing.md",
    )

    from_tool = call_tool(client, "read_audit_trail", {"run_id": "run-safety"})
    from_endpoint = client.get("/trace/run-safety").json()

    assert from_tool == from_endpoint
    assert [event["caller_id"] for event in from_tool["events"]] == [AGENT_ID]


def test_resource_without_run_headers_is_audited(client: TestClient, tmp_path: Path) -> None:
    """Reads the policy with no correlation metadata and checks the database still records one
    `policy.read`, under a run the gateway started for the agent."""
    rpc(client, "resources/read", {"uri": "support://policies/ticket_routing.md"})
    settings = gateway_settings(tmp_path)
    events = read_state(settings, "SELECT run_id, caller_id, event_type FROM run_events")
    assert len(events) == 1
    assert events[0][1:] == (AGENT_ID, "policy.read")
    assert read_state(settings, "SELECT run_id, caller_id FROM runs") == [events[0][:2]]


def test_resource_validates_the_correlation_run_id(client: TestClient) -> None:
    """Reads the policy with a traversal run id in the `_meta` envelope and expects a controlled
    error.

    Correlation metadata is client-supplied, so it is validated like any other input.
    """
    rpc(
        client,
        "resources/read",
        {"uri": "support://policies/ticket_routing.md", **correlation("../invalid")},
        error="Invalid arguments",
    )


def test_legacy_correlation_headers_are_ignored(client: TestClient, tmp_path: Path) -> None:
    """Reads the policy with the legacy `X-MCP-Run-ID` header set but no `_meta`.

    Checks the event is recorded under a run the gateway started, not the header's. Correlation
    moved to `_meta`; the old header must not form a second, parallel path.
    """
    client.headers.update({"X-MCP-Run-ID": "run-from-header"})
    rpc(client, "resources/read", {"uri": "support://policies/ticket_routing.md"})

    settings = gateway_settings(tmp_path)
    run_ids = [row[0] for row in read_state(settings, "SELECT run_id FROM run_events")]
    assert "run-from-header" not in run_ids
    assert [(run_id,) for run_id in run_ids] == read_state(settings, "SELECT run_id FROM runs")


def test_audit_trail_is_read_in_pages_that_continue_where_the_last_one_ended(
    client: TestClient, tmp_path: Path
) -> None:
    """Records five events for the caller, then reads the trail two at a time over the tool,
    and the first page over the endpoint as well.

    Each page holds at most `limit` events and names where the next one starts; the last names
    none, and the endpoint returns the same page as the tool. A limit past the maximum is refused.
    """
    store = gateway_store(gateway_settings(tmp_path))
    for index in range(5):
        add_event(store, "run-pages", f"event.{index}")
    store.close()

    pages, after = [], None
    while True:
        arguments: dict[str, Any] = {"run_id": "run-pages", "limit": 2}
        if after is not None:
            arguments["after"] = after
        page = call_tool(client, "read_audit_trail", arguments)
        pages.append([event["event_type"] for event in page["events"]])
        after = page["next_after"]
        if after is None:
            break

    assert pages == [["event.0", "event.1"], ["event.2", "event.3"], ["event.4"]]
    first_page = call_tool(client, "read_audit_trail", {"run_id": "run-pages", "limit": 2})
    assert client.get("/trace/run-pages", params={"limit": 2}).json() == first_page
    assert client.get("/trace/run-pages", params={"limit": 201}).status_code == 422
    call_tool(client, "read_audit_trail", {"run_id": "run-pages", "limit": 201}, error="Invalid")


BIGINT_MAX = 2**63 - 1


@pytest.mark.parametrize("after", [-1, BIGINT_MAX + 1])
def test_an_audit_cursor_outside_the_stored_range_is_refused_alike(
    client: TestClient, after: int
) -> None:
    """Sends a cursor below zero and one past PostgreSQL's largest `bigint`, over REST and over MCP.

    Checks both interfaces refuse it as invalid input: a 422 and the redacted invalid-arguments
    tool error, never a server failure.
    """
    response = client.get("/trace/run-cursor", params={"after": after})
    assert response.status_code == 422

    call_tool(client, "read_audit_trail", {"run_id": "run-cursor", "after": after}, error="Invalid")


@pytest.mark.named_runs
def test_the_largest_stored_cursor_is_accepted_and_ends_the_trail(client: TestClient) -> None:
    """Reads after PostgreSQL's largest `bigint`, over REST and over MCP.

    Checks both answer an empty last page: nothing comes after it, and nothing is refused.
    """
    call_tool(client, "read_policy", {"run_id": "run-cursor"})

    response = client.get("/trace/run-cursor", params={"after": BIGINT_MAX})
    assert response.status_code == 200
    assert response.json()["events"] == [] and response.json()["next_after"] is None

    page = call_tool(
        client, "read_audit_trail", {"run_id": "run-cursor", "after": BIGINT_MAX}
    )
    assert page["events"] == [] and page["next_after"] is None


@pytest.mark.named_runs
def test_operator_approval_is_recorded_as_a_span(client: TestClient, recorded_spans) -> None:
    """Proposes a creation, has the operator approve it, and checks exactly one
    `governance.approve` span was recorded carrying the approval id, approver and run id.

    The approval must appear in the trace, not only in the run events. The operator endpoint is
    plain REST with no ambient span, so attributes set on the current span would be silently
    discarded.
    """
    challenge = create_issue(client)
    operator_approve(client, challenge["approval_request_id"])

    approvals = [
        span for span in recorded_spans.get_finished_spans() if span.name == "governance.approve"
    ]
    assert len(approvals) == 1
    attributes = approvals[0].attributes
    assert attributes["approval.request_id"] == challenge["approval_request_id"]
    assert attributes["approval.approver_id"] == OPERATOR_ID
    assert attributes["mcp.run_id"] == "run-safety"


@pytest.mark.named_runs
def test_governance_decision_span_records_outcome(client: TestClient, recorded_spans) -> None:
    """Proposes a creation and checks one `governance.create_linear_issue` span was recorded with
    the `input_required` outcome and the team it was for."""
    create_issue(client)

    decisions = [
        span
        for span in recorded_spans.get_finished_spans()
        if span.name == "governance.create_linear_issue"
    ]
    assert [span.attributes["governance.outcome"] for span in decisions] == ["input_required"]
    assert decisions[0].attributes["linear.team_id"] == TEAM_ID
