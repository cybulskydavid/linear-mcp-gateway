"""One operation for each case in a reporting system."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from proxy.core.errors import ApprovalError
from proxy.core.kinds import ApprovalPayload
from proxy.identity.persons import CallerIdentity
from proxy.operations.create_linear_issue.kind import case_issue_id
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import SourceCaseKey, StoredOperation
from support.gateway_helpers import (
    SOURCE_CASE,
    TEAM_ID,
    approve_in_store,
    approve_without_executing,
    call_tool,
    change_state,
    decide,
    expire_all_proposals,
    for_source,
    gateway_service,
    gateway_settings,
    operator_approve,
    read_state,
    service_of,
)
from support.simulated_linear import SimulatedLinear


@pytest.mark.named_runs
def test_a_second_run_on_the_same_source_case_is_pointed_at_the_first(client: TestClient) -> None:
    """Proposes a creation for one Sentry case, then raises the same case from other runs.

    Checks that:
    - a second run, in other words, gets `existing_case` pointing at the first proposal, and
      proposes nothing of its own;
    - the first run's identical retry still gets its own proposal back;
    - once the first run has created the issue, a later run gets `existing_case` with that issue;
    - a different case is proposed as usual;
    - the source is part of the approved request, so a retry naming another case is refused, and
      one that drops it is not a valid call.
    """
    first_arguments = for_source("run-a", "Checkout failing after 4.2.0")
    first = call_tool(client, "create_linear_issue", first_arguments)
    assert first["status"] == "input_required"
    approval_id = first["approval_request_id"]

    second = call_tool(
        client, "create_linear_issue", for_source("run-b", "Payments broken in production")
    )
    assert second["status"] == "existing_case"
    assert second["approval_request_id"] == approval_id
    assert second["state"] == "pending_approval"
    assert second["issue"] is None and second["adapter_called"] is False
    assert second["source"] == SOURCE_CASE

    again = call_tool(client, "create_linear_issue", first_arguments)
    assert again["approval_request_id"] == approval_id

    operator_approve(client, approval_id)
    retry = {**first_arguments, "approval": {"approval_request_id": approval_id}}
    call_tool(
        client,
        "create_linear_issue",
        {**retry, "source": {"system": "sentry", "case_id": "PAY-999"}},
        error="approved arguments mismatch",
    )
    without_source = {key: value for key, value in retry.items() if key != "source"}
    call_tool(client, "create_linear_issue", without_source, error="Invalid arguments")
    created = call_tool(
        client,
        "create_linear_issue",
        {**first_arguments, "approval": {"approval_request_id": approval_id}},
    )
    assert created["status"] == "ok"

    third = call_tool(
        client, "create_linear_issue", for_source("run-c", "Checkout regression again")
    )
    assert third["status"] == "existing_case" and third["state"] == "completed"
    assert third["issue"]["issue_id"] == created["issue"]["issue_id"]

    other_case = {"system": "sentry", "case_id": "PAY-999@4.2.0"}
    other = call_tool(
        client, "create_linear_issue", for_source("run-d", "Refunds failing", other_case)
    )
    assert other["status"] == "input_required"

    events = client.get("/trace/run-b").json()["events"]
    assert [event["event_type"] for event in events] == ["tool.create_linear_issue.existing_case"]
    assert events[0]["details"]["approval_request_id"] == approval_id
    assert events[0]["details"]["source_case_id"] == "PAY-123@4.2.0"


@pytest.mark.named_runs
def test_an_expired_undecided_proposal_lets_its_source_case_go(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes for a source case, lets the proposal expire undecided, then raises the case again.

    Checks the new run gets a proposal of its own, and that a third run is then pointed at it: an
    expired proposal authorizes nothing, so it no longer answers the case.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout failing"))
    expire_all_proposals(tmp_path)

    second = call_tool(client, "create_linear_issue", for_source("run-b", "Payments broken"))
    assert second["status"] == "input_required"
    assert second["approval_request_id"] != first["approval_request_id"]

    third = call_tool(client, "create_linear_issue", for_source("run-c", "Checkout down"))
    assert third["status"] == "existing_case"
    assert third["approval_request_id"] == second["approval_request_id"]


def _change_stored_request(
    tmp_path: Path, approval_id: str, change: str, **parameters: str
) -> None:
    """Changes the request stored with the proposal, as `change`, an expression of `request`."""
    assert (
        change_state(
            gateway_settings(tmp_path),
            f"UPDATE operations SET request = {change} WHERE approval_request_id = :approval_id",
            approval_id=approval_id,
            **parameters,
        )
        == 1
    )


@pytest.mark.named_runs
@pytest.mark.parametrize("decision", ["none", "approval", "rejection", "withdrawal"])
def test_a_proposal_of_text_a_rule_now_refuses_lets_its_source_case_go_unless_rejected(
    client: TestClient, tmp_path: Path, decision: str
) -> None:
    """Proposes for a source case and stores a zero-width space in the proposal's title, as a
    gateway before the rule that refuses it stored it; leaves it undecided, approves it without
    carrying it out, rejects it, or approves it and withdraws the approval; then raises the case
    again from another run, in text without that character.

    Checks an undecided or approved one gives the case to the new run's proposal and moves to the
    past proposals as it was, as an expired one does: it can be neither approved nor carried out,
    and its standing says why it was set aside. Checks a rejected one keeps the case, as any
    rejection does, and so does a withdrawn approval.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout failing"))
    approval_id = first["approval_request_id"]
    _change_stored_request(
        tmp_path,
        approval_id,
        "request || jsonb_build_object('title', CAST(:title AS text))",
        title="Checkout fails\u200bin EU",
    )
    if decision in ("approval", "withdrawal"):
        approve_without_executing(tmp_path, approval_id)
    if decision in ("rejection", "withdrawal"):
        assert decide(client, approval_id, reject=True).status_code == 200

    second = call_tool(client, "create_linear_issue", for_source("run-b", "Payments broken"))

    settings, where = gateway_settings(tmp_path), "WHERE approval_request_id = :approval_id"
    kept = read_state(settings, f"SELECT state FROM operations {where}", approval_id=approval_id)
    past = read_state(
        settings, f"SELECT state FROM past_proposals {where}", approval_id=approval_id
    )
    if decision in ("rejection", "withdrawal"):
        assert second["status"] == "existing_case" and second["state"] == "rejected"
        assert second["approval_request_id"] == approval_id
        assert (kept, past) == ([("rejected",)], [])
    else:
        assert second["status"] == "input_required"
        assert second["approval_request_id"] != approval_id
        state = "approved" if decision == "approval" else "pending_approval"
        assert (kept, past) == ([], [(state,)])
        standing = service_of(client).decisions.approval_status(approval_id).message
        assert "because it holds text this gateway now refuses from agents" in standing


@pytest.mark.named_runs
def test_a_proposal_whose_request_cannot_be_read_keeps_its_source_case(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes for a source case, removes the title from the request stored with the proposal,
    then raises the case again from another run.

    Checks the new run is pointed at the first proposal: what it asks for cannot be told, so it is
    left for an operator to look at, not taken over.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout failing"))
    _change_stored_request(tmp_path, first["approval_request_id"], "request - 'title'")

    second = call_tool(client, "create_linear_issue", for_source("run-b", "Payments broken"))

    assert second["status"] == "existing_case" and second["state"] == "pending_approval"
    assert second["approval_request_id"] == first["approval_request_id"]


@pytest.mark.named_runs
def test_a_source_case_keeps_the_issue_id_it_was_first_given(tmp_path: Path) -> None:
    """Proposes for a case, lets the proposal expire and proposes again, then closes that proposal
    holding an id a gateway before revision 0003 derived from its key, and proposes a third time.
    Also proposes another case, and the same case as another caller.

    Checks the first proposal's issue id is the case's, each later one for the case keeps the id
    the case had, also one derived the earlier way, and another case or caller has its own: Linear
    then refuses a second issue for one case, whichever of its operations sends it.
    """
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    agent = CallerIdentity(user_id="agent")

    def proposed(
        run_id: str, *, caller: CallerIdentity = agent, source: dict[str, str] = SOURCE_CASE
    ) -> StoredOperation:
        arguments = for_source(run_id, f"Checkout failing in {run_id}", source)
        result = service.proposals.answer(
            request=CreateLinearIssueRequest(**arguments), caller=caller
        )
        assert result.status == "input_required"
        operation = service.store.get_proposal(result.approval_request_id)
        assert operation is not None
        return operation

    first = proposed("run-a")
    case = SourceCaseKey(
        caller_id="agent",
        target_scope=TEAM_ID,
        system=SOURCE_CASE["system"],
        case_id=SOURCE_CASE["case_id"],
    )
    assert first.target_id == case_issue_id(case)

    expire_all_proposals(tmp_path)
    second = proposed("run-b")
    earlier = "803bd912-57b4-4d4a-acb6-2843b01a0408"
    change_state(
        settings,
        "UPDATE operations SET state = 'closed', target_id = :earlier "
        "WHERE approval_request_id = :approval_id",
        earlier=earlier,
        approval_id=second.approval_request_id,
    )
    third = proposed("run-c")

    another_case = proposed("run-d", source={"system": "sentry", "case_id": "PAY-999"})
    another_caller = proposed("run-e", caller=CallerIdentity(user_id="another-agent"))
    assert second.target_id == first.target_id
    assert third.target_id == earlier
    ids = {first.target_id, another_case.target_id, another_caller.target_id}
    assert len(ids) == 3
    service.store.close()


@pytest.mark.named_runs
def test_an_approval_whose_case_went_to_a_newer_proposal_never_executes(tmp_path: Path) -> None:
    """Approves a proposal that nothing carries out, lets it expire, and proposes the case's next
    alert. Then moves the earlier approval's expiry an hour ahead, as a clock set back would see
    it, or a gateway from before expiry was judged by the database, by its own clock.

    Checks the earlier approval still cannot be carried out, neither in the gateway's own pass nor
    on the agent's retry: it was set aside when the case went to the newer proposal. Once that one
    is approved, Linear is sent one creation.
    """
    linear = SimulatedLinear(prefix="OPS")
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings, adapter=linear.adapter(TEAM_ID))
    caller = CallerIdentity(user_id="agent")
    request = CreateLinearIssueRequest(**for_source("run-a", "Checkout failing"))
    earlier = service.proposals.answer(request=request, caller=caller)
    approve_in_store(service.store, earlier.approval_request_id)
    expires = "UPDATE operations SET expires_at = {} WHERE approval_request_id = :approval_id"
    change_state(settings, expires.format("now()"), approval_id=earlier.approval_request_id)

    later = service.proposals.answer(
        request=CreateLinearIssueRequest(**for_source("run-b", "Payments broken")), caller=caller
    )
    assert later.status == "input_required"
    change_state(
        settings,
        expires.format("now() + interval '1 hour'"),
        approval_id=earlier.approval_request_id,
    )

    service.execution.run_stored(earlier.approval_request_id)
    retry = request.model_copy(
        update={"approval": ApprovalPayload(approval_request_id=earlier.approval_request_id)}
    )
    with pytest.raises(ApprovalError, match="expired"):
        service.proposals.answer(request=retry, caller=caller)
    assert linear.creations == 0

    approve_in_store(service.store, later.approval_request_id)
    service.execution.run_stored(later.approval_request_id)
    assert linear.creations == 1 and len(linear.issues) == 1
    inspect = service.decisions.inspect_approval
    assert inspect(earlier.approval_request_id).status == "expired"
    assert inspect(later.approval_request_id).status == "completed"
    service.store.close()


@pytest.mark.named_runs
def test_two_runs_racing_on_one_source_case_bind_it_once(tmp_path: Path) -> None:
    """Proposes eight different creations for one source case at the same time.

    Checks exactly one becomes a proposal and every other run is pointed at it.
    """
    service = gateway_service(gateway_settings(tmp_path))
    caller = CallerIdentity(user_id="agent")
    requests = [
        CreateLinearIssueRequest(**for_source(f"run-{index}", f"Checkout failing, take {index}"))
        for index in range(8)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda request: service.proposals.answer(request=request, caller=caller),
                requests,
            )
        )

    proposals = [result for result in results if result.status == "input_required"]
    pointers = [result for result in results if result.status == "existing_case"]
    assert len(proposals) == 1 and len(pointers) == 7
    assert {pointer.approval_request_id for pointer in pointers} == {
        proposals[0].approval_request_id
    }
    service.store.close()


@pytest.mark.parametrize(
    "source",
    [
        {"system": "Sentry", "case_id": "PAY-1"},
        {"system": "sentry", "case_id": "has a space"},
        {"system": "sentry", "case_id": ""},
        {"system": "sentry", "case_id": "PAY-1", "url": "https://example.invalid"},
    ],
)
def test_a_malformed_source_case_is_refused_before_anything_is_stored(
    client: TestClient, source: dict[str, str]
) -> None:
    """Proposes with a source whose system is not a lowercase slug, whose id has a space or is
    empty, or which carries a field the contract does not define.

    Each is refused as invalid arguments and leaves nothing in the run's audit trail.
    """
    call_tool(
        client,
        "create_linear_issue",
        for_source("run-bad-source", "Checkout failing", source),
        error="Invalid arguments",
    )
    assert client.get("/trace/run-bad-source").json()["events"] == []


@pytest.mark.named_runs
def test_a_rejected_source_case_stays_decided(client: TestClient) -> None:
    """Rejects a proposal that answers a source case, then raises the same case from a new run.

    Checks the new run is pointed at the rejected operation, with the operator's reason, rather
    than asking the operator about the same case again.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout failing"))
    assert decide(client, first["approval_request_id"], reject=True).status_code == 200

    again = call_tool(client, "create_linear_issue", for_source("run-b", "Payments broken"))
    assert again["status"] == "existing_case"
    assert again["state"] == "rejected"
    assert "closes the case" in again["message"]
    assert again["approval_request_id"] == first["approval_request_id"]
    assert again["justification"] == "Checked against SLA"


def test_a_case_s_issue_id_stays_what_earlier_releases_derived() -> None:
    """Derives the issue id of a fixed source case and compares it to a pinned value.

    The id is what keeps Linear from taking a second issue for one case, also from a request that
    a database restored from an earlier release still holds. Deriving it another way gives that
    request a different id, which Linear then accepts.
    """
    case = SourceCaseKey(
        caller_id="agent",
        target_scope=TEAM_ID,
        system=SOURCE_CASE["system"],
        case_id=SOURCE_CASE["case_id"],
    )

    assert case_issue_id(case) == "37f6fde3-e959-4a31-9c56-f91a4a28ddbf"


@pytest.mark.named_runs
def test_an_existing_case_shows_the_issue_exactly_as_it_was_created(client: TestClient) -> None:
    """Creates an issue for a source case, then has another run propose for the same case.

    Checks the agent is shown the created issue whole, every field as the creation returned it, and
    the operator's view of the approval shows the same issue.
    """
    first = call_tool(client, "create_linear_issue", for_source("run-a", "Checkout fails"))
    approval_id = first["approval_request_id"]
    operator_approve(client, approval_id)
    approved = {
        **for_source("run-a", "Checkout fails"),
        "approval": {"approval_request_id": approval_id},
    }
    created = call_tool(client, "create_linear_issue", approved)
    assert created["status"] == "ok"

    again = call_tool(client, "create_linear_issue", for_source("run-b", "Checkout fails again"))

    assert again["status"] == "existing_case"
    assert again["issue"] == created["issue"]
    shown = service_of(client).decisions.approval_status(approval_id).issue
    assert shown is not None and shown.model_dump(mode="json") == created["issue"]
