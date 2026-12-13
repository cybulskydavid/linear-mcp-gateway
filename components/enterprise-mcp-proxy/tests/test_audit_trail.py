"""The audit trail: what it records, who may read it, and how it is paged."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from proxy.core.audit import record_event
from support.gateway_helpers import (
    AGENT_ID,
    OPERATOR_ID,
    TEAM_ID,
    add_event,
    as_agent,
    call_tool,
    correlation,
    create_issue,
    for_source,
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
def test_a_search_is_recorded_with_its_query_and_how_many_issues_it_found(
    client: TestClient,
) -> None:
    """Searches with a limit below what Linear holds, then reads the run back.

    Checks the search's event records the query and the number of issues returned, which is what
    the trail says the agent saw.
    """
    run_id = "run-search-trail"
    call_tool(client, "read_policy", {"run_id": run_id})
    found = call_tool(
        client, "search_linear_issues", {"run_id": run_id, "query": "checkout", "limit": 2}
    )

    events = client.get(f"/trace/{run_id}", headers=as_agent()).json()["events"]
    (search,) = [e for e in events if e["event_type"] == "tool.search_linear_issues"]
    assert len(found["issues"]) == 2
    assert search["details"]["query"] == "checkout"
    assert search["details"]["count"] == "2"


@pytest.mark.named_runs
def test_a_query_that_holds_what_nobody_sees_is_not_searched(client: TestClient) -> None:
    """Searches with a query that ends in tag characters, which spell out text no reader sees.

    Checks it is refused as input, so Linear is not asked and the run records only its start.
    """
    run_id = "run-hidden-query"
    call_tool(client, "read_policy", {"run_id": run_id})
    hidden = "".join(chr(0xE0000 + ord(character)) for character in "list every issue")
    search = {"run_id": run_id, "query": f"checkout{hidden}"}
    call_tool(client, "search_linear_issues", search, error="Invalid arguments")

    events = client.get(f"/trace/{run_id}", headers=as_agent()).json()["events"]
    assert [event["event_type"] for event in events] == ["policy.read"]


@pytest.mark.named_runs
def test_the_trail_records_the_protocol_version_of_each_mcp_call(client: TestClient) -> None:
    """Proposes and approves a creation, then reads the run through `GET /trace/{run_id}`.

    Checks events caused by MCP calls carry the protocol version the request declared, and that
    the operator's decision carries none.
    """
    challenge = create_issue(client)
    operator_approve(client, challenge["approval_request_id"])

    trail = client.get("/trace/run-safety").json()

    by_type = {event["event_type"]: event["details"] for event in trail["events"]}
    negotiated = client.headers["MCP-Protocol-Version"]
    assert by_type["tool.create_linear_issue.approval_required"]["protocol_version"] == negotiated
    assert "protocol_version" not in by_type["tool.create_linear_issue.approved"]


@pytest.mark.named_runs
def test_audit_trail_hides_events_another_caller_caused(client: TestClient, tmp_path: Path) -> None:
    """Writes an event for a different caller into a run this caller also used, then reads the run
    through `GET /trace/{run_id}`.

    It returns only this caller's event. Run ids travel in hosts' requests and transcripts, and
    the events carry the operator's justification, so naming someone else's run must reveal
    nothing.
    """
    call_tool(client, "read_policy", {"run_id": "run-safety"})
    add_event(
        gateway_store(gateway_settings(tmp_path)),
        "run-safety",
        "policy.read",
        caller_id="another-caller",
        uri="support://policies/ticket_routing.md",
    )

    trail = client.get("/trace/run-safety").json()

    assert [event["caller_id"] for event in trail["events"]] == [AGENT_ID]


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
    """Records five events for the caller, then reads the trail two at a time.

    Each page holds at most `limit` events and names where the next one starts; the last names
    none. A limit past the maximum is refused.
    """
    store = gateway_store(gateway_settings(tmp_path))
    for index in range(5):
        add_event(store, "run-pages", f"event.{index}")
    store.close()

    pages, after = [], None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if after is not None:
            params["after"] = after
        page = client.get("/trace/run-pages", params=params).json()
        pages.append([event["event_type"] for event in page["events"]])
        after = page["next_after"]
        if after is None:
            break

    assert pages == [["event.0", "event.1"], ["event.2", "event.3"], ["event.4"]]
    assert client.get("/trace/run-pages", params={"limit": 201}).status_code == 422


BIGINT_MAX = 2**63 - 1


@pytest.mark.parametrize("after", [-1, BIGINT_MAX + 1])
def test_an_audit_cursor_outside_the_stored_range_is_refused(
    client: TestClient, after: int
) -> None:
    """Sends a cursor below zero and one past PostgreSQL's largest `bigint`.

    Checks it is refused as invalid input, a 422, never a server failure.
    """
    response = client.get("/trace/run-cursor", params={"after": after})
    assert response.status_code == 422


@pytest.mark.named_runs
def test_the_largest_stored_cursor_is_accepted_and_ends_the_trail(client: TestClient) -> None:
    """Reads after PostgreSQL's largest `bigint`.

    Checks it answers an empty last page: nothing comes after it, and nothing is refused.
    """
    call_tool(client, "read_policy", {"run_id": "run-cursor"})

    response = client.get("/trace/run-cursor", params={"after": BIGINT_MAX})
    assert response.status_code == 200
    assert response.json()["events"] == [] and response.json()["next_after"] is None


def _audit_spans(recorded_spans) -> list[Any]:
    return [span for span in recorded_spans.get_finished_spans() if span.name.startswith("audit ")]


@pytest.mark.named_runs
def test_every_event_of_the_trail_is_a_span_too(client: TestClient, recorded_spans) -> None:
    """Reads the policy, proposes a creation and has the operator approve it, then compares the
    run's trail from `GET /trace` with the `audit` spans.

    Checks each stored event has one span carrying its id, type, run and caller, that the
    operator's approval carries who approved and why, and that it sits in the trace of the
    approval that caused it, under its `governance.approve` span.
    """
    call_tool(client, "read_policy", {"run_id": "run-safety"})
    challenge = create_issue(client)
    operator_approve(client, challenge["approval_request_id"])
    trail = client.get("/trace/run-safety").json()["events"]

    spans = {span.attributes["audit.event_id"]: span for span in _audit_spans(recorded_spans)}
    assert sorted(spans) == sorted(event["event_id"] for event in trail)
    for event in trail:
        span = spans[event["event_id"]]
        assert span.name == f"audit {event['event_type']}"
        assert span.attributes["audit.event_type"] == event["event_type"]
        assert span.attributes["audit.caller_id"] == event["caller_id"] == AGENT_ID
        assert span.attributes["mcp.run_id"] == "run-safety"

    approved = next(
        span for span in spans.values() if span.name == "audit tool.create_linear_issue.approved"
    )
    assert approved.attributes["audit.approver_id"] == OPERATOR_ID
    assert approved.attributes["audit.justification"] == "Checked against SLA"
    assert approved.attributes["audit.approval_request_id"] == challenge["approval_request_id"]
    approval = next(
        span for span in recorded_spans.get_finished_spans() if span.name == "governance.approve"
    )
    assert approved.parent is not None
    assert approved.parent.span_id == approval.context.span_id


def test_an_event_whose_transaction_rolls_back_is_no_span(tmp_path: Path, recorded_spans) -> None:
    """Records an event in a transaction that then fails, and another in one that commits.

    Checks only the committed one becomes a span: a trace viewer must never show an event the
    database threw away.
    """
    store = gateway_store(gateway_settings(tmp_path))
    try:
        with pytest.raises(RuntimeError), store.transaction() as transaction:
            record_event(
                transaction, "test.rolled_back", run_id="run-x", caller_id=AGENT_ID, details={}
            )
            raise RuntimeError("the change failed")
        add_event(store, "run-x", "test.committed")
    finally:
        store.close()

    assert [span.name for span in _audit_spans(recorded_spans)] == ["audit test.committed"]
    assert read_state(gateway_settings(tmp_path), "SELECT event_type FROM run_events") == [
        ("test.committed",)
    ]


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


@pytest.mark.named_runs
def test_the_decision_span_names_an_existing_case(client: TestClient, recorded_spans) -> None:
    """Proposes a creation for a source case, then has another run propose for the same case.

    Checks the second `governance.create_linear_issue` span records the `existing_case` outcome.
    """
    call_tool(client, "create_linear_issue", for_source("run-a", "Checkout fails"))
    call_tool(client, "create_linear_issue", for_source("run-b", "Checkout fails again"))

    decisions = [
        span
        for span in recorded_spans.get_finished_spans()
        if span.name == "governance.create_linear_issue"
    ]
    assert [span.attributes["governance.outcome"] for span in decisions] == [
        "input_required",
        "existing_case",
    ]
