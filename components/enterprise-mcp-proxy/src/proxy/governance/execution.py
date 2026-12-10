"""Carrying out an approved operation in Linear.

Three things start an execution: the operator's approval, the agent's retry, and the gateway's own
pass over approvals nothing has executed. All of them go through `OperationExecution.run`, which
claims the operation before it calls Linear, so whichever comes first executes and the others find
the result.

Whether a failed call may be tried again is decided in one place, `_create_issue_once`:
- the adapter raises `LinearUnavailable` only when Linear certainly acted on nothing. The claim is
  released and the approval stands, so the next pass or retry tries again;
- any other failure may follow a request Linear received. The operation becomes `unknown`, which
  nothing retries, until an operator settles it in `proxy.governance.settlement`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from opentelemetry import trace

from proxy.errors import (
    LinearBusy,
    LinearCredentialRefused,
    LinearUnreachable,
    OperationConflict,
    OperationInFlight,
)
from proxy.governance import audit
from proxy.governance.audit import record_event, trace_id
from proxy.governance.operation import (
    OperationIdentity,
    is_served,
    readable_request,
    stored_request,
)
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import (
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.models import AdapterIssue
from proxy.models import (
    CreateLinearIssueSuccess,
    LinearIssue,
)
from proxy.persistence import OperationState, ProxyStore, StoredOperation
from proxy.settings import ProxySettings

_logger = logging.getLogger(__name__)
_tracer = trace.get_tracer("enterprise-mcp-proxy")

# After Linear refused the gateway's credential, the next attempt waits this long, whoever starts
# it on whichever replica, and twice as long each time. The credential is read at startup, so most
# often only a new deployment can change the answer.
CREDENTIAL_RETRY_SECONDS = 60.0
CREDENTIAL_RETRY_MAX_SECONDS = 900.0
# After its rate limiter refused a call, as long as Linear asks for: this long if it does not say,
# and never more than its longest documented window.
RATE_LIMIT_RETRY_SECONDS = 60.0
RATE_LIMIT_RETRY_MAX_SECONDS = 3600.0

_NOT_SENT_REASONS = {LinearCredentialRefused: "credential_refused", LinearBusy: "rate_limited"}
_HELD_BY = {reason: refusal for refusal, reason in _NOT_SENT_REASONS.items()}
CHANGED_MEANWHILE = "Operation changed during {}; inspect its current state"


def record_issue(  # noqa: PLR0913 - each part of the record is a keyword argument
    store: ProxyStore,
    *,
    adapter_name: str,
    proposal: StoredOperation,
    operation_key: str,
    run_id: str,
    issue: AdapterIssue,
    event_type: str,
    details: dict[str, str | None],
    protocol_version: str | None = None,
) -> CreateLinearIssueSuccess:
    """Store the issue as the operation's result, with the event that says how it came to be."""
    response = CreateLinearIssueSuccess(
        status="ok",
        trace_id=trace_id(run_id),
        adapter=adapter_name,
        issue=LinearIssue.model_validate(issue, from_attributes=True),
    )
    with store.transaction() as transaction:
        if not transaction.complete_operation(
            idempotency_key=operation_key, response_payload=response.model_dump(mode="json")
        ):
            during = "completion" if event_type == audit.EXECUTED else "reconciliation"
            raise OperationConflict(CHANGED_MEANWHILE.format(during))
        record_event(
            transaction,
            event_type,
            run_id=run_id,
            caller_id=proposal.caller_id,
            details={
                "approval_request_id": proposal.approval_request_id,
                "issue_id": issue.issue_id,
                **details,
            },
            protocol_version=protocol_version,
        )
    return response


class OperationExecution:
    """The only code that creates issues in Linear."""

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        adapter: LinearAdapter,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._store = store
        self._adapter = adapter
        self.clock = clock

    def _waits_for(self) -> type[LinearUnreachable] | None:
        """What keeps every execution waiting now, whoever starts it, if anything does.

        The hold is in the shared database, so a rate limit or a refused credential one replica
        met keeps the others from asking Linear too.
        """
        held = self._store.linear_backoff()
        if held.refusal is None or held.retry_at is None or held.retry_at <= self.clock():
            return None
        return _HELD_BY.get(held.refusal, LinearUnreachable)

    def _unreachable(self, error: LinearUnavailable) -> LinearUnreachable:
        """The refusal to report, noting when Linear should next be asked."""
        now = self.clock()
        if isinstance(error, LinearRateLimited):
            asked = error.retry_after
            seconds = RATE_LIMIT_RETRY_SECONDS if asked is None else max(asked, 1.0)
            seconds = min(seconds, RATE_LIMIT_RETRY_MAX_SECONDS)
            self._store.hold_linear(
                _NOT_SENT_REASONS[LinearBusy], until=now + timedelta(seconds=seconds), now=now
            )
            _logger.warning("Linear's rate limit is reached retry_in_seconds=%s", seconds)
            return LinearBusy()
        if not isinstance(error, LinearRefusedCredential):
            return LinearUnreachable()
        refusals = self._store.hold_linear_for_credential(
            _NOT_SENT_REASONS[LinearCredentialRefused],
            now=now,
            first_wait=CREDENTIAL_RETRY_SECONDS,
            longest=CREDENTIAL_RETRY_MAX_SECONDS,
        )
        _logger.error("Linear refused the gateway's credential refusals=%s", refusals)
        return LinearCredentialRefused()

    def starting(self) -> None:
        """A gateway starting may have a new credential, which nothing has refused yet."""
        self._store.forget_credential_refusals()

    def _credential_accepted(self) -> None:
        """Linear took the credential, so the next refusal of it waits the shortest time again.

        The issue exists by now: failing to note this must not keep its outcome from being
        recorded, so it is logged and otherwise ignored.
        """
        try:
            self._store.reset_credential_refusals()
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
    ) -> CreateLinearIssueSuccess:
        """Claim the operation, create the issue once, and record the decision it carried out.

        Linear is sent the request as it was stored, which is what the operator approved: an
        agent's retry only matched it by hash, and the gateway's own pass has nothing else. Nothing
        is rebuilt from it, so a request stored before the agent's contract changed is carried out
        as it was approved.

        The claim is committed before the external call, so at most one execution per key ever
        reaches the adapter, and a crash during the call leaves the claim to say so. The adapter is
        made ready first: a credential it cannot obtain leaves the operation approved, not claimed.
        """
        approved = stored_request(proposal)
        waits_for = self._waits_for()
        if waits_for is not None:
            raise waits_for()
        try:
            self._adapter.ensure_ready()
        except LinearUnavailable as exc:
            raise self._unreachable(exc) from None
        with self._store.transaction() as transaction:
            claimed = transaction.claim_execution(
                idempotency_key=identity.key,
                caller_id=caller.user_id,
                request_hash=identity.request_hash,
                approval_request_id=proposal.approval_request_id or "",
            )
        if not claimed:
            raise OperationInFlight()

        issue = self._create_issue_once(
            proposal=proposal, approved=approved, caller=caller, operation_key=identity.key
        )

        # The completion and the event recording the decision it carried out commit together. If
        # either fails, the operation stays claimed and blocked, like any unobserved outcome,
        # rather than completed with no record of who approved it.
        try:
            return record_issue(
                self._store,
                adapter_name=self._adapter.name,
                proposal=proposal,
                operation_key=identity.key,
                run_id=approved["run_id"],
                issue=issue,
                event_type=audit.EXECUTED,
                details={
                    "approver_id": proposal.approver_id,
                    "justification": proposal.justification,
                    "executed_by": executed_by,
                },
                protocol_version=caller.protocol_version,
            )
        except OperationConflict:
            self._sent_after_closing(proposal=proposal, operation_key=identity.key, issue=issue)
            raise

    def _create_issue_once(
        self,
        *,
        proposal: StoredOperation,
        approved: Mapping[str, Any],
        caller: CallerIdentity,
        operation_key: str,
    ) -> AdapterIssue:
        """Call the adapter exactly once, and decide whether a failure may be tried again.

        Only a failure the adapter is certain came before Linear acted on anything releases the
        claim. Any other may or may not have created the issue, and the proxy cannot tell which,
        so a second attempt could create it twice.
        """
        try:
            with _tracer.start_as_current_span("linear.create_issue") as span:
                span.set_attribute("linear.team_id", self._settings.linear.team_id)
                issue = self._adapter.create_issue(
                    title=approved["title"],
                    description=approved["description"],
                    # Stored on Linear's own scale.
                    priority=approved["priority"],
                    issue_id=proposal.linear_issue_id,
                    idempotency_key=operation_key,
                )
                span.set_attribute("linear.issue_id", issue.issue_id)
        except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome unknown
            unreachable = self._unreachable(exc) if isinstance(exc, LinearUnavailable) else None
            if unreachable is None:
                # Only this line records what kind of failure left the outcome unknown, which is
                # what the operator needs to know. The exception's own text is withheld, because an
                # adapter error quotes the request back.
                _logger.error(
                    "Linear adapter failed; operation left unknown "
                    "adapter=%s exception_type=%s run_id=%s key=%s",
                    self._adapter.name,
                    type(exc).__name__,
                    approved["run_id"],
                    operation_key,
                )
        else:
            self._credential_accepted()
            return issue

        with self._store.transaction() as transaction:
            leave = (
                transaction.mark_unknown if unreachable is None else transaction.release_execution
            )
            # An operator may have settled it while this call waited. What they recorded stands, and
            # an event that contradicts it would be false.
            left = leave(operation_key)
            if left:
                details: dict[str, str | None] = {"idempotency_key": operation_key}
                if unreachable is not None:
                    details["reason"] = _NOT_SENT_REASONS.get(type(unreachable), "not_reached")
                record_event(
                    transaction,
                    audit.UNKNOWN if unreachable is None else audit.NOT_SENT,
                    run_id=approved["run_id"],
                    caller_id=caller.user_id,
                    details=details,
                    protocol_version=caller.protocol_version,
                )
        if not left:
            if unreachable is None:
                self._sent_after_closing(proposal=proposal, operation_key=operation_key, issue=None)
            raise OperationConflict(CHANGED_MEANWHILE.format("execution"))
        if unreachable is not None:
            raise unreachable
        raise OperationConflict(
            "Execution outcome is unknown. Do not retry creation; reconcile with Linear."
        )

    def _sent_after_closing(
        self, *, proposal: StoredOperation, operation_key: str, issue: AdapterIssue | None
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
                "linear_issue_id": proposal.linear_issue_id,
            }
            if issue is None:
                details["outcome"] = "unknown"
            else:
                details["issue_id"] = issue.issue_id
            record_event(
                transaction,
                audit.SENT_AFTER_CLOSING,
                run_id=stored_request(proposal)["run_id"],
                caller_id=proposal.caller_id,
                details=details,
            )
        _logger.error(
            "A request reached Linear after an operator closed its operation "
            "approval_request_id=%s issue_id=%s",
            proposal.approval_request_id,
            issue.issue_id if issue is not None else "unknown",
        )

    # -- Started by the gateway itself --------------------------------------------------------

    def run_stored(self, approval_request_id: str) -> LinearUnreachable | None:
        """Carry out a stored approval if it may still be; returns what kept it from Linear, if
        anything did.

        It runs under the key and hash the proposal was stored with: the stored operation is what
        the operator approved. Deriving them again from the request would tie every approval to
        the request's shape at the time, and one approved before a field was added would never be
        found. A proposal approved for a target this gateway no longer serves, or whose stored
        request cannot be read, is not carried out. The stored state says what happened, so nothing
        else is reported.
        """
        proposal = self._store.get_proposal(approval_request_id)
        if (
            proposal is None
            or proposal.state is not OperationState.approved
            or proposal.used_at is not None
            or proposal.expired
        ):
            return None
        request = readable_request(proposal)
        if request is None or not is_served(request, self._settings):
            _logger.warning(
                "An approval is for a target this gateway does not serve, or its request cannot "
                "be read; it is not carried out approval_request_id=%s",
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
        except LinearUnreachable as unreachable:
            return unreachable
        except OperationConflict as conflict:
            # Another execution claimed it first, or its outcome is now unknown: either way the
            # stored state says so, and this pass has nothing left to do.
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

    def resumable(self, *, approved_before: datetime | None = None) -> list[str]:
        """Approvals nothing has executed, if Linear can be called now; otherwise none.

        A stop cut them off, or Linear could not be called when they were given. None holds a
        claim, so Linear acted on nothing for any of them and carrying them out cannot repeat a
        creation. Asking for a credential once, here, keeps an outage of that to one attempt per
        pass however many approvals wait on it. After Linear refused one, or its rate limit was
        reached, passes ask nothing until it is time.
        """
        if self._waits_for() is not None:
            return []
        waiting = self._store.list_unexecuted_approvals(approved_before=approved_before)
        if not waiting:
            return []
        try:
            self._adapter.ensure_ready()
        except LinearUnavailable as exc:
            self._unreachable(exc)
            _logger.warning("Linear cannot be called; approved operations waiting=%s", len(waiting))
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
