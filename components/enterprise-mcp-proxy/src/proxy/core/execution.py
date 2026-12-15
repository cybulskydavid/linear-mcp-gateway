"""Carrying out an approved operation, through its kind.

Three things start an execution: the operator's approval, the agent's retry, and the gateway's own
pass over approvals nothing has executed. All of them go through `OperationExecution.run`, which
claims the operation before it calls Linear, so whichever comes first executes and the others find
the result.

Whether a failed call may be tried again is decided in one place, `_create_issue_once`:
- the kind raises `IntegrationUnavailable` only when its integration certainly acted on nothing.
  The claim is released and the approval stands, so the next pass or retry tries again;
- any other failure may follow a request Linear received. The operation becomes `unknown`, which
  nothing retries, until an operator settles it in `proxy.core.settlement`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

from proxy.core import audit
from proxy.core.audit import record_event
from proxy.core.errors import (
    NoLongerAccepted,
    NotSent,
    NotSentCredentialRefused,
    NotSentRateLimited,
    OperationConflict,
    OperationInFlight,
)
from proxy.core.integration_errors import (
    CREDENTIAL_REFUSED,
    RATE_LIMITED,
    IntegrationBusy,
    IntegrationCredentialRefused,
    IntegrationHold,
    IntegrationUnavailable,
)
from proxy.core.kinds import GovernedRequest, OperationKind, Outcome
from proxy.core.operation import (
    OperationIdentity,
    is_served,
    readable_request,
    stored_request,
)
from proxy.identity.persons import CallerIdentity
from proxy.persistence import OperationState, ProxyStore, StoredOperation, StoreTransaction
from proxy.settings import ProxySettings

_logger = logging.getLogger(__name__)

# At most this many approvals nothing has executed are read at a time, as a backlog may be any size.
RESUME_BATCH = 100

# What the kind's call made, from `execute` to `outcome`: one type, so a kind whose two methods
# disagree is refused where it is put together, not after its call has changed something.
FoundT = TypeVar("FoundT")
RequestT = TypeVar("RequestT", bound=GovernedRequest)
ResultT = TypeVar("ResultT", bound=BaseModel)
# What an operation made, which its kind reads back from the result it stored.
MadeT = TypeVar("MadeT", bound=BaseModel)

_NOT_SENT_REASONS = {
    NotSentCredentialRefused: CREDENTIAL_REFUSED,
    NotSentRateLimited: RATE_LIMITED,
}
_HELD_BY = {reason: refusal for refusal, reason in _NOT_SENT_REASONS.items()}
CHANGED_MEANWHILE = "Operation changed during {}; inspect its current state"


@dataclass(frozen=True)
class _Attempt:
    """One try at carrying out an approval: in which run, for whom, under which key, and whether an
    agent's retry or the gateway made it, as the event of an execution says."""

    run_id: str
    caller: CallerIdentity
    key: str
    by: Literal["agent", "gateway"]


def record_outcome(  # noqa: PLR0913 - each part of the record is a keyword argument
    store: ProxyStore,
    *,
    proposal: StoredOperation,
    operation_key: str,
    run_id: str,
    outcome: Outcome[ResultT],
    event_type: str,
    details: dict[str, str | None],
    protocol_version: str | None = None,
) -> ResultT:
    """Store the outcome as the operation's result, with the event that says how it came to be."""
    response = outcome.response
    with store.transaction() as transaction:
        if not transaction.complete_operation(
            idempotency_key=operation_key, response_payload=response.model_dump(mode="json")
        ):
            executed = audit.OperationEvents(proposal.tool_name).executed
            during = "completion" if event_type == executed else "reconciliation"
            raise OperationConflict(CHANGED_MEANWHILE.format(during))
        record_event(
            transaction,
            event_type,
            run_id=run_id,
            caller_id=proposal.caller_id,
            details={
                "approval_request_id": proposal.approval_request_id,
                "issue_id": outcome.reference,
                **details,
            },
            protocol_version=protocol_version,
        )
    return response


class OperationExecution(Generic[RequestT, FoundT, MadeT, ResultT]):
    """The only code that carries out an operation of its kind."""

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        kind: OperationKind[RequestT, FoundT, MadeT, ResultT],
    ) -> None:
        self._settings = settings
        self._store = store
        self._kind = kind
        self._events = audit.OperationEvents(kind.name)
        self._hold = IntegrationHold(store, kind.integration)

    @property
    def kind(self) -> OperationKind[RequestT, FoundT, MadeT, ResultT]:
        """The kind of operation this carries out."""
        return self._kind

    @property
    def events(self) -> audit.OperationEvents:
        """What can happen to an operation of this kind, by the names the audit trail uses."""
        return self._events

    def _waits_for(self) -> type[NotSent] | None:
        """What keeps every execution waiting now, whoever starts it, if anything does.

        The hold is in the shared database, so a rate limit or a refused credential one replica
        met keeps the others from asking Linear too.
        """
        refusal = self._hold.refusal()
        if refusal is None:
            return None
        return _HELD_BY.get(refusal, NotSent)

    def _unreachable(self, error: IntegrationUnavailable) -> NotSent:
        """The refusal to report, noting when the integration should next be asked."""
        name = self._kind.integration_name
        if isinstance(error, IntegrationBusy):
            seconds = self._hold.rate_limited(error.retry_after)
            _logger.warning("%s's rate limit is reached retry_in_seconds=%s", name, seconds)
            return NotSentRateLimited(name)
        if not isinstance(error, IntegrationCredentialRefused):
            return NotSent(name)
        refusals = self._hold.credential_refused()
        _logger.error("%s refused the gateway's credential refusals=%s", name, refusals)
        return NotSentCredentialRefused(name)

    def starting(self) -> None:
        """A gateway starting may have a new credential, which nothing has refused yet."""
        self._hold.starting()

    def _credential_accepted(self) -> None:
        """Linear took the credential, so the next refusal of it waits the shortest time again.

        The issue exists by now: failing to note this must not keep its outcome from being
        recorded, so it is logged and otherwise ignored.
        """
        try:
            self._hold.credential_accepted()
        except Exception as exc:  # noqa: BLE001 - best effort: the issue already exists
            _logger.warning(
                "Could not reset the count of credential refusals exception_type=%s",
                type(exc).__name__,
            )

    def run(
        self,
        *,
        caller: CallerIdentity,
        proposal: StoredOperation,
        identity: OperationIdentity,
        executed_by: Literal["agent", "gateway"],
    ) -> ResultT:
        """Claim the operation, carry it out once, and record the decision it carried out.

        Linear is sent the request as it was stored, which is what the operator approved: an
        agent's retry only matched it by hash, and the gateway's own pass has nothing else. Nothing
        is rebuilt from it, so a request stored before the agent's contract changed is carried out
        as it was approved. One that holds what the rules for an agent's request refuse today is
        not carried out at all, whoever approved it: an approval given before those rules was
        given on pages that did not mark what they refuse.

        The claim is committed before the external call, so at most one execution per key ever
        reaches the integration, and a crash during the call leaves the claim to say so. The kind is
        made ready first: a credential it cannot obtain leaves the operation approved, not claimed,
        and the trail records the attempt as one that sent nothing, unless the approval was settled
        meanwhile. An attempt the hold keeps back records nothing, as it asked nobody.
        """
        approved = stored_request(proposal, self._kind)
        if not self._kind.accepted(approved):
            raise NoLongerAccepted()
        waits_for = self._waits_for()
        if waits_for is not None:
            raise waits_for(self._kind.integration_name)
        attempt = _Attempt(
            run_id=approved["run_id"], caller=caller, key=identity.key, by=executed_by
        )
        try:
            self._kind.ready()
        except IntegrationUnavailable as exc:
            raise self._not_ready(
                self._unreachable(exc), proposal=proposal, identity=identity, attempt=attempt
            ) from None
        with self._store.transaction() as transaction:
            claimed = transaction.claim_execution(
                idempotency_key=identity.key,
                caller_id=caller.user_id,
                request_hash=identity.request_hash,
                approval_request_id=proposal.approval_request_id or "",
            )
        if not claimed:
            raise OperationInFlight()

        found = self._create_issue_once(proposal=proposal, approved=approved, attempt=attempt)
        outcome = self._kind.outcome(found, run_id=approved["run_id"])

        # The completion and the event recording the decision it carried out commit together. If
        # either fails, the operation stays claimed and blocked, like any unobserved outcome,
        # rather than completed with no record of who approved it.
        try:
            return record_outcome(
                self._store,
                proposal=proposal,
                operation_key=identity.key,
                run_id=approved["run_id"],
                outcome=outcome,
                event_type=self._events.executed,
                details={
                    "approver_id": proposal.approver_id,
                    "justification": proposal.justification,
                    "executed_by": executed_by,
                },
                protocol_version=caller.protocol_version,
            )
        except OperationConflict:
            self._sent_after_closing(
                proposal=proposal, operation_key=identity.key, reference=outcome.reference
            )
            raise

    def _not_ready(
        self,
        unreachable: NotSent,
        *,
        proposal: StoredOperation,
        identity: OperationIdentity,
        attempt: _Attempt,
    ) -> OperationConflict:
        """What to raise for an attempt the kind could not make ready, recorded if the approval it
        was for still stands.

        The approval was read before the integration was asked, and another execution or an
        operator may have settled it since. What they recorded stands: this attempt then records
        nothing, and is told the operation changed.
        """
        with self._store.transaction() as transaction:
            stands = transaction.approval_stands(
                idempotency_key=identity.key,
                caller_id=attempt.caller.user_id,
                request_hash=identity.request_hash,
                approval_request_id=proposal.approval_request_id or "",
            )
            if stands:
                self._record_not_sent(transaction, unreachable, attempt)
        return unreachable if stands else OperationConflict(CHANGED_MEANWHILE.format("execution"))

    def _create_issue_once(
        self,
        *,
        proposal: StoredOperation,
        approved: Mapping[str, Any],
        attempt: _Attempt,
    ) -> FoundT:
        """Call the kind exactly once, and decide whether a failure may be tried again.

        Only a failure the kind is certain came before its integration acted on anything releases
        the claim. Any other may or may not have carried it out, and the proxy cannot tell which,
        so a second attempt could carry it out twice.
        """
        try:
            found = self._kind.execute(proposal, approved, operation_key=attempt.key)
        except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome unknown
            unreachable = (
                self._unreachable(exc) if isinstance(exc, IntegrationUnavailable) else None
            )
            if unreachable is None:
                # Only this line records what kind of failure left the outcome unknown, which is
                # what the operator needs to know. The exception's own text is withheld, because an
                # adapter error quotes the request back.
                _logger.error(
                    "%s adapter failed; operation left unknown "
                    "adapter=%s exception_type=%s run_id=%s key=%s",
                    self._kind.integration_name,
                    self._kind.client_name,
                    type(exc).__name__,
                    attempt.run_id,
                    attempt.key,
                )
        else:
            self._credential_accepted()
            return found

        with self._store.transaction() as transaction:
            leave = (
                transaction.mark_unknown if unreachable is None else transaction.release_execution
            )
            # An operator may have settled it while this call waited. What they recorded stands, and
            # an event that contradicts it would be false.
            left = leave(attempt.key)
            if left and unreachable is None:
                record_event(
                    transaction,
                    self._events.unknown,
                    run_id=attempt.run_id,
                    caller_id=attempt.caller.user_id,
                    details={"idempotency_key": attempt.key},
                    protocol_version=attempt.caller.protocol_version,
                )
            elif left and unreachable is not None:
                self._record_not_sent(transaction, unreachable, attempt)
        if not left:
            if unreachable is None:
                self._sent_after_closing(
                    proposal=proposal, operation_key=attempt.key, reference=None
                )
            raise OperationConflict(CHANGED_MEANWHILE.format("execution"))
        if unreachable is not None:
            raise unreachable
        raise OperationConflict(
            "Execution outcome is unknown. Do not retry creation; reconcile with "
            f"{self._kind.integration_name}."
        )

    def _record_not_sent(
        self, transaction: StoreTransaction, unreachable: NotSent, attempt: _Attempt
    ) -> None:
        """Record an attempt that sent nothing, under its key, with the reason and who made it, in a
        transaction that finds or leaves its approval standing.

        The log says so once that transaction has committed: a line for an event the database then
        threw away would tell of an attempt the trail does not have.
        """
        reason = _NOT_SENT_REASONS.get(type(unreachable), "not_reached")
        record_event(
            transaction,
            self._events.not_sent,
            run_id=attempt.run_id,
            caller_id=attempt.caller.user_id,
            details={"idempotency_key": attempt.key, "reason": reason, "attempted_by": attempt.by},
            protocol_version=attempt.caller.protocol_version,
        )
        transaction.after_commit(
            partial(
                _logger.warning,
                "Nothing was sent to %s reason=%s run_id=%s key=%s",
                self._kind.integration_name,
                reason,
                attempt.run_id,
                attempt.key,
            )
        )

    def _sent_after_closing(
        self, *, proposal: StoredOperation, operation_key: str, reference: str | None
    ) -> None:
        """Record a request that reached Linear after an operator closed its operation, if it did.

        Closing cannot stop a request already on its way: a replica paused after its last look at
        the operation sends it when it resumes, and no check before sending rules that out. What
        keeps it from duplicating anything is Linear, which holds at most one issue under the
        case's id. So the request creates no issue if the case has one, and otherwise creates the
        one the case's next operation is reconciled against. The closing stands; the trail says
        what came after it.
        """
        with self._store.transaction() as transaction:
            if transaction.state_of(operation_key) is not OperationState.closed:
                return
            details: dict[str, str | None] = {
                "approval_request_id": proposal.approval_request_id,
                "linear_issue_id": proposal.target_id,
            }
            if reference is None:
                details["outcome"] = "unknown"
            else:
                details["issue_id"] = reference
            record_event(
                transaction,
                self._events.sent_after_closing,
                run_id=stored_request(proposal, self._kind)["run_id"],
                caller_id=proposal.caller_id,
                details=details,
            )
        _logger.error(
            "A request reached %s after an operator closed its operation "
            "approval_request_id=%s issue_id=%s",
            self._kind.integration_name,
            proposal.approval_request_id,
            reference if reference is not None else "unknown",
        )

    # -- Started by the gateway itself --------------------------------------------------------

    def run_stored(self, approval_request_id: str) -> NotSent | None:
        """Carry out a stored approval if it may still be; returns what kept it from Linear, if
        anything did.

        It runs under the key and hash the proposal was stored with: the stored operation is what
        the operator approved. Deriving them again from the request would tie every approval to
        the request's shape at the time, and one approved before a field was added would never be
        found. A proposal of another kind, one approved for a target this gateway no longer serves,
        or one whose stored request cannot be read, is not carried out. The stored state says what
        happened, so nothing else is reported.
        """
        proposal = self._store.get_proposal(approval_request_id)
        if (
            proposal is None
            or proposal.state is not OperationState.approved
            or proposal.used_at is not None
            or proposal.expired
        ):
            return None
        request = readable_request(proposal, self._kind)
        if request is None or not is_served(request, self._kind.served_target):
            _logger.warning(
                "An approval is of another kind of operation, for a target this gateway does not "
                "serve, or its request cannot be read; it is not carried out "
                "approval_request_id=%s",
                approval_request_id,
            )
            return None
        try:
            self.run(
                caller=CallerIdentity(user_id=proposal.caller_id),
                proposal=proposal,
                identity=OperationIdentity(
                    request_hash=proposal.request_hash, key=proposal.idempotency_key
                ),
                executed_by="gateway",
            )
        except NotSent as unreachable:
            return unreachable
        except OperationConflict as conflict:
            # Another execution claimed it first, or its outcome is now unknown: either way the
            # stored state says so, and this pass has nothing left to do. Or it holds what the rules
            # refuse today, and stays approved until it is withdrawn or expires.
            _logger.info(
                "An approval was not carried out by this pass approval_request_id=%s reason=%s",
                approval_request_id,
                type(conflict).__name__,
            )
        except Exception as exc:  # noqa: BLE001 - left executing, for the operator to reconcile
            # A failure after the claim leaves the operation executing, for the operator to
            # reconcile. The approval is recorded either way.
            _logger.error(
                "Executing an approved operation failed approval_request_id=%s exception_type=%s",
                approval_request_id,
                type(exc).__name__,
            )
        return None

    def last_approval(self) -> datetime | None:
        """When the latest approval of this kind that nothing has executed was given, or None."""
        return self._store.last_unexecuted_approval(tool_name=self._kind.name)

    def resumable(
        self, *, approved_before: datetime | None = None, after: tuple[datetime, str] | None = None
    ) -> list[tuple[datetime, str]]:
        """A batch of the approvals of this kind nothing has executed, if Linear can be called now;
        otherwise none. Each comes with when it was approved: the last of a batch is the `after` of
        the next.

        Another kind's approvals are not listed: they ask nothing of this kind's integration. A stop
        cut them off, or Linear could not be called when they were given. None holds a
        claim, so Linear acted on nothing for any of them and carrying them out cannot repeat a
        creation. Asking for a credential once, with the first batch, keeps an outage of that to one
        attempt per pass however many approvals wait on it. After Linear refused one, or its rate
        limit was reached, passes ask nothing until it is time.
        """
        if self._waits_for() is not None:
            return []
        waiting = self._store.list_unexecuted_approvals(
            tool_name=self._kind.name,
            limit=RESUME_BATCH,
            approved_before=approved_before,
            after=after,
        )
        if not waiting or after is not None:
            return waiting
        try:
            self._kind.ready()
        except IntegrationUnavailable as exc:
            self._unreachable(exc)
            _logger.warning(
                "%s cannot be called; approved operations waiting=%s",
                self._kind.integration_name,
                len(waiting),
            )
            return []
        return waiting

    def resume(self, approval_request_id: str) -> bool:
        """Carry out one approval nothing has executed; False if Linear could not be called.

        One that fails for a reason of its own is logged and left as it stands, and the others are
        still tried. Linear being out of reach is not: the rest would only wait on it too.
        """
        try:
            reachable = self.run_stored(approval_request_id) is None
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the other resumes
            _logger.error(
                "Could not resume an approved operation approval_request_id=%s exception_type=%s",
                approval_request_id,
                type(exc).__name__,
            )
            return True
        _logger.info(
            "Tried to resume an approved operation approval_request_id=%s linear_reachable=%s",
            approval_request_id,
            reachable,
        )
        return reachable
