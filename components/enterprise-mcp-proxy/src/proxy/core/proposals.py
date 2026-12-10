"""An agent's creation, from proposal to the one execution an operator's decision allows.

Every answer a creation can get is decided here: a replay of the stored result, a refusal, a pause
for an operator, a pointer to the operation that already answers its source case, or one execution.
What operators decide is `decisions`; the call to Linear is `execution`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Generic

from opentelemetry import trace

from proxy.core.audit import record_event, trace_id
from proxy.core.execution import OperationExecution
from proxy.core.operation import (
    IN_FLIGHT_STATES,
    OperationIdentity,
    created,
    identify,
)
from proxy.core.runs import Runs
from proxy.errors import (
    ApprovalError,
    ApprovalPending,
    AuthorizationError,
    IdempotencyConflict,
    OperationConflict,
    OperationInFlight,
)
from proxy.identity.persons import CallerIdentity
from proxy.models import (
    ApprovedResponse,
    CreateLinearIssueRequest,
    CreateLinearIssueSuccess,
    ExistingCaseAnswer,
    InputRequiredResponse,
    MadeT,
    RejectedResponse,
    SourceCase,
)
from proxy.persistence import (
    OperationState,
    ProxyStore,
    SourceCaseKey,
    StoredOperation,
    StoreTransaction,
)
from proxy.settings import ProxySettings

_tracer = trace.get_tracer("enterprise-mcp-proxy")

_MUTATING_TOOL = "create_linear_issue"
_PROPOSABLE_STATES = frozenset({OperationState.pending_approval, OperationState.approved})
_EXISTING_CASE = (
    "This source case already has an operation, so nothing new was proposed. Follow that "
    "operation instead of proposing another."
)
_REJECTED_CASE = (
    "An operator rejected an issue for this source case, which closes the case: no request that "
    "names it is proposed again, whatever else it changes. If the incident has become a new one, "
    "the reporting system has a new case id for it. Otherwise tell a person, with the reason given."
)
_AWAITING_EXECUTION = (
    "An operator approved this exact request, and the gateway carries it out by itself. Nothing "
    "was created yet. Do not propose it again; repeat this call later for the issue."
)

_REJECTED = (
    "An operator rejected this request. The refusal is final: retrying it creates nothing. A "
    "changed request is a new proposal for an operator to decide, unless it names the same source "
    "case, which the refusal closes."
)

_CLOSED = (
    "An operator closed this request without a confirmed issue, because what became of it in "
    "{integration} was never established. Retrying it creates nothing. A changed request is a new "
    "proposal for an operator to decide."
)

CreationResult = (
    InputRequiredResponse
    | ApprovedResponse
    | CreateLinearIssueSuccess
    | ExistingCaseAnswer[MadeT]
    | RejectedResponse
)
_OUTCOMES: dict[type, str] = {
    InputRequiredResponse: "input_required",
    ApprovedResponse: "approved",
    ExistingCaseAnswer: "existing_case",
    RejectedResponse: "rejected",
}


@dataclass(frozen=True)
class ReadyToExecute:
    """An approved creation with everything checked that can be without calling Linear."""

    request: CreateLinearIssueRequest
    caller: CallerIdentity
    proposal: StoredOperation
    identity: OperationIdentity


def _still_answers(operation: StoredOperation) -> bool:
    """True while the operation still answers its source case.

    A proposal that expired before anything executed it, decided or not, authorizes nothing any
    more, so it lets the case go; the proposal that takes the case over retires it for good.
    Anything that started executing keeps the case: it may have created the issue, and only an
    operator can say whether it did. A rejection keeps it too: the operator decided the case, and
    its next alert should not ask them again. One closed without an issue lets it go: the case
    still needs one.
    """
    if operation.state is OperationState.closed:
        return False
    return operation.state not in _PROPOSABLE_STATES or not operation.expired


def _source_details(request: CreateLinearIssueRequest) -> dict[str, str]:
    """The source case as audit details."""
    return {"source_system": request.source.system, "source_case_id": request.source.case_id}


class ProposalIntake(Generic[MadeT]):
    """Governed creation: what an agent's `create_linear_issue` gets, and when it reaches Linear."""

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        execution: OperationExecution[
            CreateLinearIssueRequest, Any, MadeT, CreateLinearIssueSuccess
        ],
        runs: Runs,
    ) -> None:
        self.settings = settings
        self.store = store
        self.execution = execution
        self.runs = runs

    def create_linear_issue(
        self,
        *,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
    ) -> CreationResult[MadeT]:
        """Both halves of a creation, for a caller that may wait for Linear."""
        answer = self.answer_or_prepare(request=request, caller=caller)
        return self.execute(answer) if isinstance(answer, ReadyToExecute) else answer

    def execute(self, ready: ReadyToExecute) -> CreateLinearIssueSuccess:
        """The half that calls Linear. The claim checks again that the approval still holds."""
        with _tracer.start_as_current_span("governance.execute") as span:
            span.set_attribute("mcp.run_id", ready.request.run_id)
            span.set_attribute("approval.idempotency_key", ready.identity.key)
            return self.execution.run(
                caller=ready.caller,
                proposal=ready.proposal,
                identity=ready.identity,
                executed_by="agent",
            )

    def answer_or_prepare(
        self,
        *,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
    ) -> CreationResult[MadeT] | ReadyToExecute:
        """The half that only reads and writes the gateway's own state, so a slow Linear cannot keep
        a proposal from being made."""
        self.runs.require(request.run_id, caller)
        # Hashed and stored as one value, so what an approval binds is what the operation holds.
        payload = self.execution.kind.payload(request)
        identity = identify(payload, caller_id=caller.user_id)
        with _tracer.start_as_current_span("governance.create_linear_issue") as span:
            span.set_attribute("mcp.run_id", request.run_id)
            span.set_attribute("linear.team_id", self.execution.kind.target_scope)
            span.set_attribute("approval.idempotency_key", identity.key)
            span.set_attribute("approval.supplied", request.approval is not None)
            result = self._answer_or_prepare(
                request=request, caller=caller, identity=identity, payload=payload
            )
            outcome = "ready" if isinstance(result, ReadyToExecute) else "executed"
            span.set_attribute("governance.outcome", _OUTCOMES.get(type(result), outcome))
            return result

    def _answer_or_prepare(
        self,
        *,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
        identity: OperationIdentity,
        payload: dict[str, object],
    ) -> CreationResult[MadeT] | ReadyToExecute:
        """The outcomes of a creation: replay, refusal, a pause, a pointer to the operation that
        already answers its source case, or one execution."""
        existing = self.store.get_operation(identity.key)
        answer = self._answer_from_record(
            existing=existing, request=request, caller=caller, identity=identity
        )
        if answer is not None:
            return answer

        if request.approval is None:
            return self._require_approval(
                request=request, caller=caller, identity=identity, payload=payload
            )

        proposal = self._decided_proposal(
            approval_request_id=request.approval.approval_request_id,
            caller=caller,
            request_hash=identity.request_hash,
        )
        return ReadyToExecute(request=request, caller=caller, proposal=proposal, identity=identity)

    def _answer_from_record(
        self,
        *,
        existing: StoredOperation | None,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
        identity: OperationIdentity,
    ) -> CreationResult[MadeT] | None:
        """What the state of this very operation already answers; None if it leaves the request to
        be proposed, decided or carried out."""
        if existing is None:
            return None
        if existing.state is OperationState.completed:
            return self._replay_completed_operation(
                existing=existing, request=request, identity=identity, caller=caller
            )
        if existing.state in (OperationState.rejected, OperationState.closed):
            return self._rejection(existing=existing, request=request)
        if existing.state in IN_FLIGHT_STATES:
            raise OperationInFlight()
        approved = existing.state is OperationState.approved and not existing.expired
        if approved and request.approval is None:
            return ApprovedResponse(
                status="approved",
                trace_id=trace_id(request.run_id),
                approval_request_id=str(existing.approval_request_id),
                expires_at=existing.expires_at,
                message=_AWAITING_EXECUTION,
                adapter_called=False,
            )
        return None

    def _require_approval(
        self,
        *,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
        identity: OperationIdentity,
        payload: dict[str, object],
    ) -> CreationResult[MadeT]:
        """Store the proposal and pause before any side effect.

        A request whose source case another operation still answers is not proposed: the caller
        is pointed at that operation. Looking up the case and binding it happen in
        the same write transaction, so two runs racing on one case cannot both bind it. A lapsed
        proposal the case was bound to is retired in that transaction too, so no replica can still
        approve or claim it once another answers the case.

        The answer and the event follow from the state that transaction read. An operator may have
        decided this very request since it was last looked at, and then no approval is required.
        """
        case = self._source_case_key(request=request, caller=caller)

        with self.store.transaction() as transaction:
            bound = transaction.operation_for_source_case(case)
            if (
                bound is not None
                and bound.idempotency_key != identity.key
                and _still_answers(bound)
            ):
                return self._existing_case(
                    request=request, caller=caller, case=case, bound=bound, into=transaction
                )

            proposal = transaction.reserve_proposal(
                idempotency_key=identity.key,
                approval_request_id=str(uuid.uuid4()),
                caller_id=caller.user_id,
                request_hash=identity.request_hash,
                request_payload=payload,
                lifetime=timedelta(seconds=self.settings.approval_ttl_seconds),
                # A case keeps the issue id it was first given. Its earlier operation may have been
                # closed while its request could still reach Linear, which then refuses one of the
                # two, whichever comes second.
                tool_name=_MUTATING_TOOL,
                target_id=(
                    bound.target_id if bound is not None else self.execution.kind.target_id(case)
                ),
            )
            # The key may already hold a proposal, in which case the reservation kept it: this
            # run must report that one, not the id and expiry it would have minted. A key is derived
            # from the caller and the request, so one holding anything else fails closed.
            if (
                proposal.caller_id != caller.user_id
                or proposal.request_hash != identity.request_hash
            ):
                raise IdempotencyConflict()
            waiting = proposal.state is OperationState.pending_approval
            if waiting and proposal.expired:
                raise ApprovalError("approval expired; the operator must review a new proposal")
            if waiting:
                if bound is not None and bound.idempotency_key != identity.key:
                    transaction.retire_unclaimed(bound.idempotency_key)
                transaction.bind_source_case(case, idempotency_key=identity.key)
                record_event(
                    transaction,
                    self.execution.events.proposed,
                    run_id=request.run_id,
                    caller_id=caller.user_id,
                    details={
                        "approval_request_id": str(proposal.approval_request_id),
                        **_source_details(request),
                    },
                    protocol_version=caller.protocol_version,
                )

        if not waiting:
            answer = self._answer_from_record(
                existing=proposal, request=request, caller=caller, identity=identity
            )
            if answer is None:
                raise ApprovalError("approval expired; the operator must review a new proposal")
            return answer
        return InputRequiredResponse(
            status="input_required",
            trace_id=trace_id(request.run_id),
            approval_request_id=str(proposal.approval_request_id),
            expires_at=proposal.expires_at,
            message="High-risk operation requires human approval before side effects.",
            adapter_called=False,
        )

    def _existing_case(
        self,
        *,
        request: CreateLinearIssueRequest,
        caller: CallerIdentity,
        case: SourceCaseKey,
        bound: StoredOperation,
        into: StoreTransaction,
    ) -> ExistingCaseAnswer[MadeT]:
        """Point the caller at the operation that answers its source case, and record that."""
        record_event(
            into,
            self.execution.events.existing_case,
            run_id=request.run_id,
            caller_id=caller.user_id,
            details={
                "approval_request_id": bound.approval_request_id or "",
                "state": bound.state.value,
                **_source_details(request),
            },
            protocol_version=caller.protocol_version,
        )
        return ExistingCaseAnswer[MadeT](
            status="existing_case",
            trace_id=trace_id(request.run_id),
            source=SourceCase(system=case.system, case_id=case.case_id),
            approval_request_id=bound.approval_request_id,
            state=bound.state.value,
            issue=created(bound, self.execution.kind),
            justification=(bound.justification if bound.state is OperationState.rejected else None),
            message=(_REJECTED_CASE if bound.state is OperationState.rejected else _EXISTING_CASE),
            adapter_called=False,
        )

    def _rejection(
        self, *, existing: StoredOperation, request: CreateLinearIssueRequest
    ) -> RejectedResponse:
        """The operator's refusal of this exact request, with who refused it and why. Closing it
        without an issue is one too: nothing will create it."""
        return RejectedResponse(
            status="rejected",
            trace_id=trace_id(request.run_id),
            approval_request_id=existing.approval_request_id or "",
            rejected_by=existing.approver_id or "",
            justification=existing.justification or "",
            message=(
                _CLOSED.format(integration=self.execution.kind.integration_name)
                if existing.state is OperationState.closed
                else _REJECTED
            ),
            adapter_called=False,
        )

    def _source_case_key(
        self, *, request: CreateLinearIssueRequest, caller: CallerIdentity
    ) -> SourceCaseKey:
        """The case the request names, as this caller's in the served team."""
        source = request.source
        return SourceCaseKey(
            caller_id=caller.user_id,
            target_scope=self.execution.kind.target_scope,
            system=source.system,
            case_id=source.case_id,
        )

    def _decided_proposal(
        self,
        *,
        approval_request_id: str,
        caller: CallerIdentity,
        request_hash: str,
    ) -> StoredOperation:
        """The proposal this retry may execute, or the reason it may not.

        Every condition that stands between a retry and the adapter is checked here, so no path
        reaches Linear on anything but an operator decision about this exact request.
        """
        proposal = self.store.get_proposal(approval_request_id)
        if proposal is None:
            raise ApprovalError("unknown approval_request_id")

        if proposal.caller_id != caller.user_id:
            raise ApprovalError("approval caller mismatch")
        if proposal.tool_name != _MUTATING_TOOL:
            raise ApprovalError("approval tool mismatch")
        if proposal.request_hash != request_hash:
            raise ApprovalError("approved arguments mismatch")
        if proposal.expired:
            raise ApprovalError("approval expired")
        if proposal.state is OperationState.rejected:
            raise ApprovalError("the operator rejected this proposal")
        if proposal.used_at is not None:
            raise OperationConflict("approval already used")

        if proposal.approved_at is None:
            raise ApprovalPending()
        return proposal

    def _replay_completed_operation(
        self,
        *,
        existing: StoredOperation,
        request: CreateLinearIssueRequest,
        identity: OperationIdentity,
        caller: CallerIdentity,
    ) -> CreateLinearIssueSuccess:
        """Return the stored result of a finished operation instead of creating a second issue.

        Both guards below are unreachable while the key is derived from the caller and the
        request; they fail closed should a stored operation ever disagree with its key.
        """
        if existing.caller_id != caller.user_id:
            raise AuthorizationError("idempotency caller mismatch")
        if existing.request_hash != identity.request_hash:
            raise IdempotencyConflict()

        with self.store.transaction() as transaction:
            record_event(
                transaction,
                self.execution.events.replayed,
                run_id=request.run_id,
                caller_id=caller.user_id,
                details={"idempotency_key": identity.key},
                protocol_version=caller.protocol_version,
            )

        return CreateLinearIssueSuccess.model_validate(
            {**(existing.response or {}), "idempotent_replay": True}
        )
