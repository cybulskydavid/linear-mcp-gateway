"""The runs the gateway starts, and the run ids it refuses.

Every test here is held to runs the gateway started, as callers are in production.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from proxy.core.policy import POLICY_URI
from support.gateway_helpers import (
    call_tool,
    commit,
    correlation,
    gateway_settings,
    gateway_store,
    proposal_payload,
    read_state,
    rpc,
)

UNKNOWN_RUN = "Unknown run_id. Call read_policy without a run_id to start a run"
MADE_UP = "run-made-up-by-the-agent"


def test_a_policy_read_without_a_run_starts_one_for_the_escalation(client: TestClient) -> None:
    """Reads the policy without a run id, then searches, proposes and reads the policy again under
    the run id it returned.

    Checks each call is accepted and filed under that run, in order, and that the next read without
    a run id starts another run.
    """
    run_id = call_tool(client, "read_policy", {})["run_id"]
    call_tool(client, "search_linear_issues", {"run_id": run_id, "query": "checkout"})
    proposed = call_tool(client, "create_linear_issue", proposal_payload(run_id=run_id))
    assert proposed["status"] == "input_required"
    assert call_tool(client, "read_policy", {"run_id": run_id})["run_id"] == run_id

    events = client.get(f"/trace/{run_id}").json()["events"]
    assert [event["event_type"] for event in events] == [
        "policy.read",
        "tool.search_linear_issues",
        "tool.create_linear_issue.approval_required",
        "policy.read",
    ]
    assert call_tool(client, "read_policy", {})["run_id"] != run_id


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("read_policy", {"run_id": MADE_UP}),
        ("search_linear_issues", {"run_id": MADE_UP, "query": "checkout"}),
        ("create_linear_issue", proposal_payload(run_id=MADE_UP)),
    ],
)
def test_a_run_id_the_gateway_did_not_start_is_refused(
    client: TestClient, tmp_path: Path, name: str, arguments: dict[str, Any]
) -> None:
    """Calls each tool that takes a run id with one the agent made up.

    Checks the call is refused with how to start a run, without quoting the id back, and that
    nothing was recorded or proposed under it.
    """
    refused = call_tool(client, name, arguments, error=UNKNOWN_RUN)

    assert MADE_UP not in json.dumps(refused)
    settings = gateway_settings(tmp_path)
    assert read_state(settings, "SELECT count(*) FROM run_events") == [(0,)]
    assert read_state(settings, "SELECT count(*) FROM operations") == [(0,)]


def test_a_run_another_caller_started_is_refused(client: TestClient, tmp_path: Path) -> None:
    """Starts a run for another caller, then has the agent search and propose under its id.

    Checks both are refused like a run nobody started: a run id belongs to the caller it was given
    to, so one caller cannot add to another's trail or reach its operations.
    """
    store = gateway_store(gateway_settings(tmp_path))
    try:
        commit(store, "start_run", caller_id="another-caller", run_id="run-theirs")
    finally:
        store.close()

    search = {"run_id": "run-theirs", "query": "checkout"}
    call_tool(client, "search_linear_issues", search, error=UNKNOWN_RUN)
    proposal = proposal_payload(run_id="run-theirs")
    call_tool(client, "create_linear_issue", proposal, error=UNKNOWN_RUN)


def test_a_resource_read_is_filed_under_a_run_the_gateway_started(
    client: TestClient, tmp_path: Path
) -> None:
    """Reads the policy resource naming a run the gateway started, then naming one the agent made
    up.

    Checks the first read is filed under that run, and the second is refused and recorded nowhere.
    """
    run_id = call_tool(client, "read_policy", {})["run_id"]
    rpc(client, "resources/read", {"uri": POLICY_URI, **correlation(run_id)})
    rpc(client, "resources/read", {"uri": POLICY_URI, **correlation(MADE_UP)}, error=UNKNOWN_RUN)

    settings = gateway_settings(tmp_path)
    events = read_state(settings, "SELECT run_id, event_type FROM run_events ORDER BY id")
    assert events == [(run_id, "policy.read"), (run_id, "policy.read")]
