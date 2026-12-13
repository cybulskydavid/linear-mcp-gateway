"""The failures the core's rules define: an approval missing or pending, a proposal or run that is
not there, an operation whose state refuses what was asked, an integration that was not called,
and a spent tool-call budget.

These are domain facts, not transport outcomes. `proxy.core` raises them without knowing whether
the caller arrived over REST or MCP, and each boundary renders them in its own vocabulary: an HTTP
status in `proxy.interfaces.http_errors`, a tool or resource error in `proxy.interfaces.mcp`.
"""

from __future__ import annotations

from proxy.identity.errors import AuthorizationError
from proxy.shared.errors import ProxyError

APPROVAL_PENDING_DETAIL = "Independent operator approval is required"
IN_FLIGHT_DETAIL = (
    "Operation is executing or its outcome is unknown. "
    "Do not retry creation; inspect the operation."
)
IDEMPOTENCY_CONFLICT_DETAIL = "stored operation does not match this request; inspect the operation"


class ApprovalError(ProxyError):
    """No operator decision authorizes this exact operation."""


class ApprovalPending(ApprovalError):
    """The proposal exists and matches, but the operator has not decided yet.

    A distinct type so the MCP layer can recognise this state without matching message text.
    """

    def __init__(self) -> None:
        super().__init__(APPROVAL_PENDING_DETAIL)


class ProposalNotFound(ProxyError):
    """No proposal is stored under the given approval request id."""


class RunNotFound(ProxyError):
    """The caller has started no run under the given run id."""

    def __init__(self) -> None:
        super().__init__(
            "Unknown run_id. Call read_policy without a run_id to start a run, and pass the "
            "run_id it returns to every later call for this escalation."
        )


class OperationConflict(ProxyError):
    """The stored operation's state does not permit what was asked."""


class OwnProposal(AuthorizationError):
    """The person deciding is the person whose agent made the proposal."""

    def __init__(self) -> None:
        super().__init__(
            "This proposal was made under your own account, so another operator has to approve "
            "it. You can still reject it."
        )


class NotServed(OperationConflict):
    """The proposal is for a target this gateway does not create issues in."""

    def __init__(self, served: str) -> None:
        super().__init__(
            f"This gateway now creates issues in {served}, so an approval would not be carried "
            "out. The agent has to propose it again."
        )


class NoLongerAccepted(OperationConflict):
    """The proposal holds text the gateway now refuses from agents: it was stored before a rule
    refused it. It is neither approved nor carried out, whoever approved it before, and a proposal
    for its source case without that text takes the case over."""

    def __init__(self) -> None:
        super().__init__(
            "This proposal holds text this gateway now refuses from agents, so it can be neither "
            "approved nor carried out. A proposal for its source case without that text takes the "
            "case over; a rejection of this one closes the case, as any rejection does."
        )


class NotSent(OperationConflict):
    """The integration could not be called, so nothing was sent and the operation was not
    started. The message names the integration as people know it."""

    template = (
        "{integration} cannot be called right now, so nothing was sent and the operation was not "
        "started. The approval still stands, and the gateway keeps trying until it expires; "
        "repeat this call later for the result."
    )

    def __init__(self, integration: str) -> None:
        super().__init__(self.template.format(integration=integration))
        self.integration = integration


class NotSentCredentialRefused(NotSent):
    """The integration refused the gateway's credential, so nothing was created."""

    template = (
        "{integration} refused the gateway's credential, so nothing was created. The approval "
        "still stands until it expires. Somebody has to fix the credential; repeating this call "
        "sooner does not help."
    )


class NotSentRateLimited(NotSent):
    """The integration's rate limiter refused the request, so nothing was created."""

    template = (
        "{integration}'s rate limit is reached, so nothing was created. The approval still stands "
        "until it expires, and the gateway tries again when {integration} allows it; repeat this "
        "call later for the result."
    )


class OperationInFlight(OperationConflict):
    """The operation is executing, or its outcome is unknown, so it must not be recreated."""

    def __init__(self) -> None:
        super().__init__(IN_FLIGHT_DETAIL)


class IdempotencyConflict(OperationConflict):
    """The operation key is bound to a different request than the one presented, or to another
    kind's operation.

    Unreachable while the key is derived from the caller and the request and one kind is served; it
    fails closed against a state database written under an older derivation, and against two kinds
    whose requests come out the same.
    """

    def __init__(self) -> None:
        super().__init__(IDEMPOTENCY_CONFLICT_DETAIL)


class RateLimited(ProxyError):
    """The caller has spent its tool-call budget; the next call is allowed after the wait."""

    def __init__(self, *, retry_after_seconds: int) -> None:
        super().__init__(f"Tool call rate limit exceeded. Retry in {retry_after_seconds} seconds.")
        self.retry_after_seconds = retry_after_seconds
