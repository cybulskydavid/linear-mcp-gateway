"""Settling an operation whose outcome nobody observed.

Linear's answer to a creation can be lost after Linear acted on it. `execution` then leaves the
operation `unknown`, and only an operator ends it here: against the issue it created, which its id
alone identifies, or, after looking, without one.

Closing without an issue cannot stop a request a paused replica still sends. Every operation for a
source case gives its issue the same id, and Linear refuses a second issue with it, so such a
request cannot create a second issue for the case.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

from proxy.core import audit
from proxy.core.audit import record_event
from proxy.core.errors import OperationConflict
from proxy.core.execution import CHANGED_MEANWHILE, record_outcome
from proxy.core.integration_errors import LookupUnsupported
from proxy.core.kinds import ByKind, OperationKind, Routed
from proxy.core.operation import (
    IN_FLIGHT_STATES,
    LONGEST_CALL,
    OTHER_KIND,
    Justification,
    ReferenceId,
    is_served,
    of_kind,
    stored_request,
)
from proxy.persistence import ProxyStore, StoredOperation
from proxy.settings import ProxySettings


class ReconciliationDecision(BaseModel):
    # Omitted, the issue is looked up by the id the operation gave it on creation.
    issue_id: ReferenceId | None = None


class ClosingDecision(BaseModel):
    """Ending an operation whose outcome is unknown without an issue to settle it against."""

    justification: Justification


class ReconciliationOutcome(BaseModel):
    """An unknown outcome, settled against the issue the operation had created."""

    status: Literal["completed"]
    issue_id: str
    # What the issue says now that was not approved. People edit issues; it is still the same one.
    differences: list[str]


_logger = logging.getLogger(__name__)

# What the kind finds, passed back to the same kind: one type, so `find` and the methods that
# read what it found cannot disagree.
FoundT = TypeVar("FoundT")

# Each names the operation's integration where it says `{integration}`.
_UNVERIFIABLE_ISSUE = "Could not verify the existing {integration} issue; operation remains blocked"
_NO_SUCH_ISSUE = (
    "{integration} has no issue under that id that the gateway can see; operation remains blocked. "
    "If you have made sure there is none, close the operation without an issue."
)
_ONLY_IN_FLIGHT = "Only executing or unknown operations can be {}"
_NOT_OURS = (
    "Issue does not match the approved operation: it does not have the id the gateway gave its "
    "own, and anything else about it can have been copied. Operation remains blocked"
)


class OperationSettlement(Generic[FoundT]):
    """The operator's ways to end an operation whose outcome is unknown."""

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        kind: OperationKind[Any, FoundT, Any, BaseModel],
    ) -> None:
        self._settings = settings
        self._store = store
        self._kind = kind
        self._events = audit.OperationEvents(kind.name)

    def reconcile(
        self,
        *,
        approval_request_id: str,
        decision: ReconciliationDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> ReconciliationOutcome:
        """Close an operation whose outcome is unknown against the issue it created.

        Without an issue named, the issue is looked up by the id the operation gave it, so the
        operator does not have to find it first. Either way it must be this operation's own issue,
        which only its id shows: the title, the text and the operation's line in it can be copied.
        What people have changed in the issue since is not held against it, but is shown and
        recorded.
        """
        proposal = self._in_flight(approval_request_id, "reconciled")

        given_id = proposal.target_id
        issue = self._read_issue(proposal=proposal, issue_id=decision.issue_id or given_id)
        if not self._kind.made_by(issue, proposal):
            raise OperationConflict(_NOT_OURS)
        differences = self._kind.differences(issue, proposal)
        details: dict[str, str | None] = {"approver_id": approver_id}
        if approver_name:
            details["approver_name"] = approver_name
        if differences:
            details["differences"] = "; ".join(differences)
        run_id = stored_request(proposal, self._kind)["run_id"]
        outcome = self._kind.outcome(issue, run_id=run_id)
        record_outcome(
            self._store,
            proposal=proposal,
            operation_key=proposal.idempotency_key,
            run_id=run_id,
            outcome=outcome,
            event_type=self._events.reconciled,
            details=details,
        )
        return ReconciliationOutcome(
            status="completed", issue_id=outcome.reference, differences=differences
        )

    def close(
        self,
        *,
        approval_request_id: str,
        decision: ClosingDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> StoredOperation:
        """End an operation whose outcome is unknown without an issue to settle it against, and
        return it as the closing's own transaction left it.

        For one that was cut off before it was sent, or whose issue the gateway cannot see. Linear
        not finding the issue does not prove there is none, so it is the operator's decision, with
        their reason. Nothing executes it again. Its source case is let go: the case still needs an
        issue, and a new proposal for it needs a new decision.

        A replica that claimed the operation and was paused, past the five minutes, can still send
        its request once it resumes. That proposal gives its issue the same id, so Linear creates
        one issue for the case, whichever request comes first, and refuses the other.
        """
        proposal = self._in_flight(approval_request_id, "closed")
        claimed_before = datetime.now(UTC) - LONGEST_CALL
        too_soon = OperationConflict(
            f"The operation was sent to {self._kind.integration_name} less than five minutes ago, "
            "and an answer may still come. Try again later."
        )
        if proposal.used_at is None or proposal.used_at > claimed_before:
            raise too_soon
        try:
            issue = self._find_issue(proposal=proposal, issue_id=proposal.target_id)
        except OperationConflict as unverifiable:
            raise OperationConflict(f"{unverifiable}. It is closed only after looking") from None
        if issue is not None:
            raise OperationConflict(
                f"{self._kind.integration_name} has the issue this operation created: "
                f"{self._kind.describe(issue)}. Reconcile the operation with it instead of closing "
                "it."
            )
        with self._store.transaction() as transaction:
            if not transaction.close_operation(
                approval_request_id=approval_request_id,
                approver_id=approver_id,
                justification=decision.justification,
                claimed_before=claimed_before,
            ):
                raise OperationConflict(CHANGED_MEANWHILE.format("closing"))
            record_event(
                transaction,
                self._events.closed,
                run_id=stored_request(proposal, self._kind)["run_id"],
                caller_id=proposal.caller_id,
                details={
                    "approval_request_id": approval_request_id,
                    "approver_id": approver_id,
                    "justification": decision.justification,
                    "was": proposal.state.value,
                    **({"approver_name": approver_name} if approver_name else {}),
                },
            )
            closed = transaction.get_proposal(approval_request_id)
            if closed is None:
                raise OperationConflict(CHANGED_MEANWHILE.format("closing"))
        return closed

    def _in_flight(self, approval_request_id: str, to_be: str) -> StoredOperation:
        """The operation of this kind whose outcome is still open, which alone can be settled."""
        proposal = self._store.get_proposal(approval_request_id)
        if proposal is None or proposal.state not in IN_FLIGHT_STATES:
            raise OperationConflict(_ONLY_IN_FLIGHT.format(to_be))
        if not of_kind(proposal, self._kind):
            raise OperationConflict(OTHER_KIND)
        return proposal

    def _read_issue(self, *, proposal: StoredOperation, issue_id: str) -> FoundT:
        """Read an issue back from Linear, or refuse, which leaves the operation blocked."""
        issue = self._find_issue(proposal=proposal, issue_id=issue_id)
        if issue is None:
            raise OperationConflict(_NO_SUCH_ISSUE.format(integration=self._kind.integration_name))
        return issue

    def _find_issue(self, *, proposal: StoredOperation, issue_id: str) -> FoundT | None:
        """Look an issue up in Linear, or refuse when Linear cannot say.

        The gateway's target must be the one the approval was given for: what another team holds
        says nothing. `None` means Linear found no such issue, and nothing else does.
        """
        request = stored_request(proposal, self._kind)
        if not is_served(request, self._kind.served_target):
            raise OperationConflict(
                _UNVERIFIABLE_ISSUE.format(integration=self._kind.integration_name)
            )

        try:
            return self._kind.find(issue_id)
        except LookupUnsupported:
            raise OperationConflict(
                "This adapter does not support external reconciliation; operation remains blocked"
            ) from None
        except Exception as exc:  # noqa: BLE001 - any failure means the issue cannot be verified
            _logger.error(
                "Could not read the issue offered for reconciliation "
                "adapter=%s exception_type=%s key=%s",
                self._kind.client_name,
                type(exc).__name__,
                proposal.idempotency_key,
            )
            raise OperationConflict(
                _UNVERIFIABLE_ISSUE.format(integration=self._kind.integration_name)
            ) from None


class Settlements:
    """The operator's ways to end an operation whose outcome is unknown, each through the
    settlement of the operation's own kind."""

    def __init__(self, *, store: ProxyStore, settlements: ByKind[OperationSettlement[Any]]) -> None:
        self._store = store
        self._settlements = settlements

    def reconcile(
        self,
        *,
        approval_request_id: str,
        decision: ReconciliationDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> ReconciliationOutcome:
        """`OperationSettlement.reconcile`, by the operation's kind."""
        return self.reconcile_routed(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        ).result

    def reconcile_routed(
        self,
        *,
        approval_request_id: str,
        decision: ReconciliationDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> Routed[ReconciliationOutcome]:
        """`reconcile`, with the name of the kind that settled it."""
        proposal = self._settleable(approval_request_id, "reconciled")
        outcome = self._settlements.of(proposal).reconcile(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        )
        return Routed(proposal.tool_name, outcome)

    def close(
        self,
        *,
        approval_request_id: str,
        decision: ClosingDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> StoredOperation:
        """`OperationSettlement.close`, by the operation's kind."""
        return self._of(approval_request_id, "closed").close(
            approval_request_id=approval_request_id,
            decision=decision,
            approver_id=approver_id,
            approver_name=approver_name,
        )

    def _of(self, approval_request_id: str, to_be: str) -> OperationSettlement[Any]:
        """The settlement of the operation's kind, refusing first what none could settle, as each
        does: an operation whose outcome is not open."""
        return self._settlements.of(self._settleable(approval_request_id, to_be))

    def _settleable(self, approval_request_id: str, to_be: str) -> StoredOperation:
        """The operation, if its outcome is open; refused otherwise, as every kind's settlement
        refuses it."""
        proposal = self._store.get_proposal(approval_request_id)
        if proposal is None or proposal.state not in IN_FLIGHT_STATES:
            raise OperationConflict(_ONLY_IN_FLIGHT.format(to_be))
        return proposal
