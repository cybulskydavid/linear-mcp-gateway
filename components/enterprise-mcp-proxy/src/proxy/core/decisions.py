"""What operators see of the gateway's operations, and what they decide about them.

A decision is only recorded here. Carrying an approved operation out in Linear is
`proxy.core.execution`, and settling an outcome nobody saw is `proxy.core.settlement`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Generic, Literal, NamedTuple, TypeVar

from opentelemetry import trace
from pydantic import BaseModel, Field

from proxy.core import measures
from proxy.core.audit import record_event
from proxy.core.errors import (
    NoLongerAccepted,
    NotSentCredentialRefused,
    NotSentRateLimited,
    NotServed,
    OperationConflict,
    OwnProposal,
    ProposalNotFound,
)
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind, ListsProposals, MadeT, Routed
from proxy.core.measures import DecisionSummary
from proxy.core.operation import (
    Justification,
    created,
    is_served,
    readable_request,
    stored_request,
)
from proxy.core.paging import parse_queue_cursor, queue_cursor
from proxy.identity.persons import same_person
from proxy.persistence import OperationState, ProxyStore, StoredOperation, Unfinished
from proxy.settings import ProxySettings
from proxy.shared.errors import ProxyError


class ApprovalDecision(BaseModel):
    request_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    justification: Justification


class ApprovalOutcome(BaseModel, Generic[MadeT]):
    """Where an approved proposal stands once the gateway has tried to carry it out.

    `completed` carries the issue. Every other status says what an operator still has to do.
    """

    status: Literal[
        "pending_approval",
        "approved",
        "executing",
        "unknown",
        "completed",
        "rejected",
        "closed",
        "expired",
    ]
    approval_request_id: str
    issue: MadeT | None = None
    message: str


# The operator's queue is read like the audit trail: a bounded page, never the whole table.
PENDING_QUEUE_DEFAULT = 50


# A proposal waiting for a decision, as the operator's queue lists one of its kind.
QueuedT = TypeVar("QueuedT", bound=BaseModel)


class ProposalQueue(BaseModel, Generic[QueuedT]):
    """One page of the proposals still open to a decision, oldest first."""

    proposals: list[QueuedT]
    # Set while more are waiting: pass it back as `after` to read the next page.
    next_after: str | None = None


_logger = logging.getLogger(__name__)
_tracer = trace.get_tracer("enterprise-mcp-proxy")

# Each names the operation's integration where it says `{integration}`.
_OUTCOME_MESSAGES = {
    "completed": "Created in {integration}.",
    "unknown": (
        "{integration}'s answer was lost or refused, so the operation is blocked. Reconcile it on "
        "its operator page."
    ),
    "executing": (
        "Another execution holds the operation. Read the proposal again; if it stays executing "
        "for more than five minutes, reconcile it."
    ),
    "approved": (
        "Approved, but not carried out: {integration} could not be called or refused the "
        "gateway's credential, or the proposal no longer matches this gateway's {integration} "
        "target. The gateway keeps trying until the proposal expires."
    ),
    "pending_approval": "Waiting for an operator decision.",
    "rejected": "Rejected by an operator; it will never execute.",
    "closed": (
        "Closed by an operator without a confirmed issue; the gateway will not try it again. "
        "Whether {integration} created one was never established. A new proposal for the same case "
        "needs a new decision, and {integration} holds at most one issue for the case."
    ),
    "expired": "Expired before anyone decided it. It can no longer be approved; the agent has to "
    "propose it again.",
}
_EXPIRED_APPROVAL = (
    "Approved, but it expired before it was carried out. Nothing was created and nothing will be; "
    "the agent has to propose it again, and an operator has to decide it again."
)

_SET_ASIDE = (
    "Set aside, so it can be neither decided nor carried out: a later proposal of the same request "
    "or for the same source case took its place, once this one had expired or because it holds "
    "text this gateway now refuses from agents; or the gateway's state was restored from a backup, "
    "which authorizes nothing, and the agent has to propose it again."
)

_REFUSED_NOW = (
    "Approved, but it will not be carried out, and nothing was created: it holds text this "
    "gateway now refuses from agents. A proposal for its source case without that text takes the "
    "case over; withdrawing this approval closes the case, as any rejection does."
)

_CREDENTIAL_REFUSED = (
    "Approved, but not carried out: {integration} refused the gateway's credential and created "
    "nothing. Fix the credential and deploy the gateway again; it carries the approval out when it "
    "starts, if the proposal has not expired by then."
)

_RATE_LIMITED = (
    "Approved, but not carried out yet: {integration}'s rate limit is reached, and nothing was "
    "created. The gateway tries again when {integration} allows it, until the proposal expires."
)
_NOT_CARRIED_OUT: dict[type, str] = {
    NotSentCredentialRefused: _CREDENTIAL_REFUSED,
    NotSentRateLimited: _RATE_LIMITED,
}


class KindReport(NamedTuple):
    """One kind's report, under the kind's name."""

    kind: str
    summary: DecisionSummary


def _as_utc(moment: datetime) -> datetime:
    """The moment in UTC; one that names no zone is already meant as UTC."""
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


class OperatorDecisions(Generic[MadeT, QueuedT]):
    """One kind's report, the entry of its proposal in the operators' queue, and the decisions on
    its operations. `queue` lists a proposal of its kind."""

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        # What it decides is the same whatever a request holds or its operation returns.
        execution: OperationExecution[Any, Any, MadeT, Any],
        queue: ListsProposals[QueuedT],
    ) -> None:
        self.settings = settings
        self.store = store
        self.execution = execution
        self._queue = queue

    def report(self, *, since: datetime) -> KindReport:
        """The kind's report on its proposals made from `since` until now."""
        return KindReport(self.execution.kind.name, self.decision_summary(since=since))

    def queued(self, operation: StoredOperation) -> QueuedT | None:
        """The operation as the queue lists it; None if its stored request cannot be read."""
        return self._queue.queued(operation)

    def decision_summary(self, *, since: datetime) -> DecisionSummary:
        """The pilot's measures for the kind's proposals made from `since` until now."""
        since = _as_utc(since)
        names = self.execution.events
        # One moment for both: a proposal decided between the two reads would be neither open nor
        # decided, and be reported as expired undecided.
        with self.store.snapshot():
            events = self.store.list_events_of_types(
                measures.event_types(names), since=since, with_earlier=names.proposed
            )
            open_approval_ids = self.store.open_approval_ids()
        return measures.summarize(
            events,
            names=names,
            open_approval_ids=open_approval_ids,
            since=since,
            until=datetime.now(UTC),
        )

    def inspect_approval(self, approval_request_id: str) -> StoredOperation:
        proposal = self.store.get_proposal(approval_request_id)
        if proposal is None:
            raise ProposalNotFound("Unknown proposal")
        return proposal

    def approve(
        self,
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> None:
        """Record the approval. `carry_out` is the other half, which can wait on Linear."""
        objection = self.objection_to_approval(
            self.inspect_approval(approval_request_id), approver_id
        )
        if objection is not None:
            raise objection
        self._decide(
            "approved",
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        )

    def objection_to_approval(
        self, proposal: StoredOperation, approver_id: str
    ) -> ProxyError | None:
        """Why this operator's approval of the proposal would be wrong, or would never be carried
        out; None if nothing speaks against it. A rejection is always possible.

        A person cannot approve what an agent proposed under their own account.
        """
        if self.is_own_proposal(proposal, approver_id):
            return OwnProposal()
        kind = self.execution.kind
        request = stored_request(proposal, kind)
        if not is_served(request, kind.served_target):
            return NotServed(kind.describe_target(kind.served_target))
        if not kind.accepted(request):
            return NoLongerAccepted()
        return None

    def carry_out(self, approval_request_id: str) -> ApprovalOutcome[MadeT]:
        """Carry a recorded approval out at once, and report where that left it.

        Execution does not wait for the agent to come back: the operator learns the issue, or why
        there is none, from the answer to their own decision.
        """
        blocked = self.execution.run_stored(approval_request_id)
        outcome = self.approval_status(approval_request_id)
        message = _NOT_CARRIED_OUT.get(type(blocked))
        if outcome.status == "approved" and blocked is not None and message is not None:
            text = message.format(integration=blocked.integration)
            return outcome.model_copy(update={"message": text})
        return outcome

    def is_own_proposal(self, proposal: StoredOperation, approver_id: str) -> bool:
        """Whether the approver is the person whose account the proposing agent used.

        A second line only. Names tell this only in a shared realm that gives a person one subject
        in every client, which a realm with pairwise subjects does not. What holds regardless is
        that an operator's account cannot act as an agent at all (`AccessTokenVerifier`).
        """
        return same_person(proposal.caller_id, approver_id)

    def reject(
        self,
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> ApprovalOutcome[MadeT]:
        """Refuse the proposal for good, or withdraw an approval nothing has acted on yet. Its
        request can never execute, and a source case it answers stays answered by the refusal.

        Answers with the proposal as the rejection's own transaction left it.
        """
        return self.outcome(
            self._decide(
                "rejected",
                approval_request_id=approval_request_id,
                decision=decision,
                approver_id=approver_id,
                approver_name=approver_name,
            )
        )

    def _decide(
        self,
        outcome: Literal["approved", "rejected"],
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None,
    ) -> StoredOperation:
        """Store the decision on the proposal and the event recording it, in one transaction, and
        return the proposal as that transaction left it.

        `approver_id` is the durable identity the decision is filed under; `approver_name`, when
        the sign-in provides one, is only there for people reading the trail.
        """
        statement = {
            "approval_request_id": approval_request_id,
            "request_hash": decision.request_hash,
            "approver_id": approver_id,
            "justification": decision.justification,
        }
        details = {"approver_name": approver_name} if approver_name else {}
        # The operator endpoint is plain REST with no ambient span, so this must open its own;
        # attributes set on get_current_span() there would be silently discarded.
        span_name = "governance.approve" if outcome == "approved" else "governance.reject"
        with _tracer.start_as_current_span(span_name) as span:
            span.set_attribute("approval.request_id", approval_request_id)
            span.set_attribute("approval.approver_id", approver_id)
            proposal = self.inspect_approval(approval_request_id)
            run_id = stored_request(proposal, self.execution.kind)["run_id"]
            names = self.execution.events
            with self.store.transaction() as transaction:
                if outcome == "approved":
                    recorded = transaction.approve_proposal(**statement)
                else:
                    refused_from = transaction.reject_proposal(**statement)
                    recorded = refused_from is not None
                    if refused_from is OperationState.approved:
                        details["withdrew_approval"] = "true"
                if not recorded:
                    raise OperationConflict(
                        "Proposal expired, changed, already decided, or executing"
                    )
                record_event(
                    transaction,
                    names.approved if outcome == "approved" else names.rejected,
                    run_id=run_id,
                    caller_id=proposal.caller_id,
                    details={
                        "approval_request_id": approval_request_id,
                        "approver_id": approver_id,
                        "justification": decision.justification,
                        **details,
                    },
                )
                decided = transaction.get_proposal(approval_request_id)
                if decided is None:
                    raise ProposalNotFound("Unknown proposal")
            span.set_attribute("mcp.run_id", run_id)
        return decided

    def approval_status(self, approval_request_id: str) -> ApprovalOutcome[MadeT]:
        """Where the proposal stands, as an approval would report it, without acting on it."""
        return self.outcome(self.inspect_approval(approval_request_id))

    def outcome(self, proposal: StoredOperation) -> ApprovalOutcome[MadeT]:
        """Where this proposal, as read, stands, as an approval would report it."""
        message = _OUTCOME_MESSAGES[proposal.status].format(
            integration=self.execution.kind.integration_name
        )
        if proposal.replaced_at is not None:
            message = _SET_ASIDE
        elif proposal.status == "expired" and proposal.state is OperationState.approved:
            message = _EXPIRED_APPROVAL
        elif proposal.status == "approved" and self._holds_refused_text(proposal):
            message = _REFUSED_NOW
        return ApprovalOutcome[MadeT](
            status=proposal.status,
            approval_request_id=proposal.approval_request_id,
            issue=created(proposal, self.execution.kind),
            message=message,
        )

    def _holds_refused_text(self, proposal: StoredOperation) -> bool:
        """Whether the proposal's stored request holds what the rules for an agent's request refuse
        today, so that an approval of it is never carried out."""
        kind = self.execution.kind
        request = readable_request(proposal, kind)
        return request is not None and not kind.accepted(request)


class Decisions(Generic[MadeT, QueuedT]):
    """The operators' one queue, and their decisions and reports, each through the decisions of
    the operation's own kind.

    Every kind's decisions share what an outcome holds and what a queue entry is: the operator's
    pages render one of each. An operation stored under a name no kind here has is listed nowhere
    and decided by nobody, since no kind can say what it would do.
    """

    def __init__(
        self, *, store: ProxyStore, decisions: ByKind[OperatorDecisions[MadeT, QueuedT]]
    ) -> None:
        self.store = store
        self._decisions = decisions

    def decision_summary(self, *, since: datetime, kind: str) -> DecisionSummary:
        """The pilot's measures for the proposals of the kind with this name made from `since`
        until now."""
        return self._decisions.named(kind).decision_summary(since=since)

    def decision_summaries(self, *, since: datetime) -> list[KindReport]:
        """Each kind's report on its proposals made from `since` until now."""
        return [part.report(since=since) for part in self._decisions]

    def pending_proposals(self, *, limit: int, after: str | None = None) -> ProposalQueue[QueuedT]:
        """One page of the operators' queue: every kind's proposals still open to a decision,
        oldest first, each listed by its own kind."""
        position = parse_queue_cursor(after) if after is not None else None
        # One more than the page tells whether another page follows.
        waiting = self.store.list_pending_proposals(limit=limit + 1, after=position)
        proposals = []
        for operation in waiting[:limit]:
            part = self._decisions.get(operation)
            if part is None:
                _logger.error(
                    "A waiting proposal is of a kind of operation this gateway does not have "
                    "approval_request_id=%s",
                    operation.approval_request_id,
                )
                continue
            queued = part.queued(operation)
            if queued is None:
                # One that cannot be read cannot be decided either, and must not hide the others.
                _logger.error(
                    "A waiting proposal cannot be read approval_request_id=%s",
                    operation.approval_request_id,
                )
                continue
            proposals.append(queued)
        # From what was read and not from what is shown, so a page of unreadable ones leads on.
        last = waiting[limit - 1] if len(waiting) > limit else None
        return ProposalQueue[QueuedT](
            proposals=proposals,
            next_after=(
                queue_cursor(last.created_at, str(last.approval_request_id)) if last else None
            ),
        )

    def unfinished_operations(
        self, which: Unfinished, *, limit: int, after: str | None = None
    ) -> tuple[list[StoredOperation], str | None]:
        """One page of what was approved and has no result, and where the next one continues."""
        position = parse_queue_cursor(after) if after is not None else None
        found = self.store.list_unfinished(which, limit=limit + 1, after=position)
        page = found[:limit]
        if len(found) <= limit:
            return page, None
        last = page[-1]
        since = last.approved_at if which == "approved" else last.used_at
        return page, queue_cursor(since or last.created_at, str(last.approval_request_id))

    def inspect_approval(self, approval_request_id: str) -> StoredOperation:
        proposal = self.store.get_proposal(approval_request_id)
        if proposal is None:
            raise ProposalNotFound("Unknown proposal")
        return proposal

    def approve(
        self,
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> None:
        """`OperatorDecisions.approve`, by the operation's kind."""
        proposal = self.inspect_approval(approval_request_id)
        # Refused as every kind's decisions refuse it first, whatever its kind.
        if same_person(proposal.caller_id, approver_id):
            raise OwnProposal()
        self._decisions.of(proposal).approve(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        )

    def objection_to_approval(
        self, proposal: StoredOperation, approver_id: str
    ) -> ProxyError | None:
        """`OperatorDecisions.objection_to_approval`, by the operation's kind."""
        if same_person(proposal.caller_id, approver_id):
            return OwnProposal()
        return self._decisions.of(proposal).objection_to_approval(proposal, approver_id)

    def carry_out(self, approval_request_id: str) -> ApprovalOutcome[MadeT]:
        """`OperatorDecisions.carry_out`, by the operation's kind."""
        return self.carry_out_routed(approval_request_id).result

    def carry_out_routed(self, approval_request_id: str) -> Routed[ApprovalOutcome[MadeT]]:
        """`carry_out`, with the name of the kind that carried it out."""
        proposal = self.inspect_approval(approval_request_id)
        outcome = self._decisions.of(proposal).carry_out(approval_request_id)
        return Routed(proposal.tool_name, outcome)

    def reject(
        self,
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> ApprovalOutcome[MadeT]:
        """`OperatorDecisions.reject`, by the operation's kind."""
        return self.reject_routed(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        ).result

    def reject_routed(
        self,
        *,
        approval_request_id: str,
        decision: ApprovalDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> Routed[ApprovalOutcome[MadeT]]:
        """`reject`, with the name of the kind that rejected it."""
        proposal = self.inspect_approval(approval_request_id)
        outcome = self._decisions.of(proposal).reject(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        )
        return Routed(proposal.tool_name, outcome)

    def approval_status(self, approval_request_id: str) -> ApprovalOutcome[MadeT]:
        """`OperatorDecisions.approval_status`, by the operation's kind."""
        return self.approval_status_routed(approval_request_id).result

    def approval_status_routed(self, approval_request_id: str) -> Routed[ApprovalOutcome[MadeT]]:
        """`approval_status`, with the name of the kind that told it."""
        proposal = self.inspect_approval(approval_request_id)
        outcome = self._decisions.of(proposal).approval_status(approval_request_id)
        return Routed(proposal.tool_name, outcome)

    def outcome_routed(self, proposal: StoredOperation) -> Routed[ApprovalOutcome[MadeT]]:
        """`OperatorDecisions.outcome` of this proposal, as read, by its kind; reads nothing."""
        return Routed(proposal.tool_name, self._decisions.of(proposal).outcome(proposal))

    def _of(self, approval_request_id: str) -> OperatorDecisions[MadeT, QueuedT]:
        """The decisions of the operation's kind; refuses an unknown operation, then one of a kind
        this gateway does not have."""
        return self._decisions.of(self.inspect_approval(approval_request_id))
