"""Only an operation's own kind acts on it: another kind's request and result can mean something
else, so every path that acts on a stored operation refuses one of another kind."""

from __future__ import annotations

import html
import logging
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from proxy.core.operation import OTHER_KIND
from proxy.errors import OperationConflict
from proxy.integrations.linear.errors import LinearUnavailable
from proxy.interfaces import mcp_layer
from proxy.settings import ProxySettings
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    agent_client,
    approve_without_executing,
    call_tool,
    change_state,
    close,
    decide,
    for_source,
    gateway_settings,
    proposal_payload,
    propose,
    read_state,
    reconcile,
    rpc,
    service_of,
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
        patch.object(mcp_layer, "CREATE_LINEAR_ISSUE", "file_linear_issue"),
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
        summary = service_of(after).decisions.decision_summary(since=since)

    assert "file_linear_issue" in names and "create_linear_issue" not in names
    told = prompt["messages"][0]["content"]["text"]
    assert told.count("file_linear_issue") == 2 and "create_linear_issue" not in told
    assert retried["status"] == "ok" and retried["idempotent_replay"] is True
    assert _stored_kind(settings, approval_id) == "create_linear_issue"
    assert (summary.proposals, summary.approved, summary.issues_created) == (1, 1, 1)
