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

from proxy.core import audit
from proxy.core.audit import record_event
from proxy.core.execution import CHANGED_MEANWHILE, issue_outcome, record_outcome
from proxy.core.operation import IN_FLIGHT_STATES, LONGEST_CALL, is_served, stored_request
from proxy.errors import OperationConflict
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import IssueLookupUnsupported, LinearIssueNotFound
from proxy.integrations.linear.models import AdapterIssue
from proxy.integrations.linear.operation_identity import operation_description, same_description
from proxy.models import (
    ClosingDecision,
    ReconciliationDecision,
    ReconciliationOutcome,
    priority_name,
)
from proxy.persistence import ProxyStore, StoredOperation
from proxy.settings import ProxySettings

_logger = logging.getLogger(__name__)

_UNVERIFIABLE_ISSUE = "Could not verify the existing Linear issue; operation remains blocked"
_NO_SUCH_ISSUE = (
    "Linear has no issue under that id that the gateway can see; operation remains blocked. If you "
    "have made sure there is none, close the operation without an issue."
)
_NOT_OURS = (
    "Issue does not match the approved operation: it does not have the id the gateway gave its "
    "own, and anything else about it can have been copied. Operation remains blocked"
)


class OperationSettlement:
    """The operator's ways to end an operation whose outcome is unknown."""

    def __init__(
        self, *, settings: ProxySettings, store: ProxyStore, adapter: LinearAdapter
    ) -> None:
        self._settings = settings
        self._store = store
        self._adapter = adapter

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
        if issue.team_id != self._settings.linear.team_id or issue.uuid != given_id:
            raise OperationConflict(_NOT_OURS)
        differences = self._differences(proposal=proposal, issue=issue)
        details: dict[str, str | None] = {"approver_id": approver_id}
        if approver_name:
            details["approver_name"] = approver_name
        if differences:
            details["differences"] = "; ".join(differences)
        run_id = stored_request(proposal)["run_id"]
        record_outcome(
            self._store,
            proposal=proposal,
            operation_key=proposal.idempotency_key,
            run_id=run_id,
            outcome=issue_outcome(issue, run_id=run_id, client_name=self._adapter.name),
            event_type=audit.RECONCILED,
            details=details,
        )
        return ReconciliationOutcome(
            status="completed", issue_id=issue.issue_id, differences=differences
        )

    def close(
        self,
        *,
        approval_request_id: str,
        decision: ClosingDecision,
        approver_id: str,
        approver_name: str | None = None,
    ) -> None:
        """End an operation whose outcome is unknown without an issue to settle it against.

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
            "The operation was sent to Linear less than five minutes ago, and an answer may still "
            "come. Try again later."
        )
        if proposal.used_at is None or proposal.used_at > claimed_before:
            raise too_soon
        try:
            issue = self._find_issue(proposal=proposal, issue_id=proposal.target_id)
        except OperationConflict as unverifiable:
            raise OperationConflict(f"{unverifiable}. It is closed only after looking") from None
        if issue is not None:
            where = f" ({issue.url})" if issue.url else ""
            raise OperationConflict(
                f"Linear has the issue this operation created: {issue.issue_id}{where}. Reconcile "
                "the operation with it instead of closing it."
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
                audit.CLOSED,
                run_id=stored_request(proposal)["run_id"],
                caller_id=proposal.caller_id,
                details={
                    "approval_request_id": approval_request_id,
                    "approver_id": approver_id,
                    "justification": decision.justification,
                    "was": proposal.state.value,
                    **({"approver_name": approver_name} if approver_name else {}),
                },
            )

    def _in_flight(self, approval_request_id: str, to_be: str) -> StoredOperation:
        """The operation whose outcome is still open, which alone can be settled."""
        proposal = self._store.get_proposal(approval_request_id)
        if proposal is None or proposal.state not in IN_FLIGHT_STATES:
            raise OperationConflict(f"Only executing or unknown operations can be {to_be}")
        return proposal

    def _read_issue(self, *, proposal: StoredOperation, issue_id: str) -> AdapterIssue:
        """Read an issue back from Linear, or refuse, which leaves the operation blocked."""
        issue = self._find_issue(proposal=proposal, issue_id=issue_id)
        if issue is None:
            raise OperationConflict(_NO_SUCH_ISSUE)
        return issue

    def _find_issue(self, *, proposal: StoredOperation, issue_id: str) -> AdapterIssue | None:
        """Look an issue up in Linear, or refuse when Linear cannot say.

        The gateway's target must be the one the approval was given for: what another team holds
        says nothing. `None` means Linear found no such issue, and nothing else does.
        """
        request = stored_request(proposal)
        if not is_served(request, self._settings):
            raise OperationConflict(_UNVERIFIABLE_ISSUE)

        try:
            return self._adapter.get_issue(issue_id)
        except IssueLookupUnsupported:
            raise OperationConflict(
                "This adapter does not support external reconciliation; operation remains blocked"
            ) from None
        except LinearIssueNotFound:
            return None
        except Exception as exc:  # noqa: BLE001 - any failure means the issue cannot be verified
            _logger.error(
                "Could not read the issue offered for reconciliation "
                "adapter=%s exception_type=%s key=%s",
                self._adapter.name,
                type(exc).__name__,
                proposal.idempotency_key,
            )
            raise OperationConflict(_UNVERIFIABLE_ISSUE) from None

    @staticmethod
    def _differences(*, proposal: StoredOperation, issue: AdapterIssue) -> list[str]:
        """What the issue says now that the operator did not approve, in words for a person."""
        request = stored_request(proposal)
        differences = []
        if issue.title != request["title"]:
            differences.append(f"title: approved {request['title']!r}, now {issue.title!r}")
        if issue.priority != request["priority"]:
            approved, now = priority_name(request["priority"]), priority_name(issue.priority)
            differences.append(f"priority: approved {approved}, now {now}")
        expected = operation_description(request["description"], proposal.idempotency_key)
        if not same_description(issue.description, expected):
            differences.append("description: changed since it was approved")
        return differences
