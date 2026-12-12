"""The failures the proxy's governance rules define.

These are domain facts, not transport outcomes. `proxy.core` raises them without knowing
whether the caller arrived over REST or MCP, and each boundary renders them in its own
vocabulary: an HTTP status in `proxy.interfaces.http_errors`, a tool or resource error in
`proxy.interfaces.mcp_layer`.

Every message here is written for the caller and is safe to return unredacted. Anything the
proxy did not anticipate is deliberately not a `ProxyError`, so a boundary can tell the two
apart without inspecting a status code, and report the unanticipated failure as an opaque
reference instead.

Every error here is either a direct subclass of `ProxyError` or descends from one. The HTTP
boundary maps exactly the direct subclasses, so a new error placed under one of them is rendered
correctly without touching the mapping.
"""

from __future__ import annotations

APPROVAL_PENDING_DETAIL = "Independent operator approval is required"
IN_FLIGHT_DETAIL = (
    "Operation is executing or its outcome is unknown. "
    "Do not retry creation; inspect the operation."
)
IDEMPOTENCY_CONFLICT_DETAIL = "stored operation does not match this request; inspect the operation"


class ProxyError(Exception):
    """Base for every governance failure a caller can provoke."""


class AuthenticationError(ProxyError):
    """No usable credential was presented.

    `credential_presented` separates a first contact from a rejected token. That is the only
    fact a boundary needs to choose an RFC 6750 challenge, and it keeps the challenge itself,
    which is HTTP vocabulary, out of the domain.
    """

    def __init__(self, detail: str, *, credential_presented: bool) -> None:
        super().__init__(detail)
        self.credential_presented = credential_presented


class IdentityProviderUnavailable(ProxyError):
    """A credential cannot be checked now. Nothing is wrong with it as far as anyone can tell."""

    def __init__(self) -> None:
        super().__init__("The identity provider cannot be reached to check this credential")


class AuthorizationError(ProxyError):
    """A valid credential that does not carry the permission this operation needs."""


class InsufficientScope(AuthorizationError):
    """A valid access token that was not granted the scope this gateway requires."""

    def __init__(self, scope: str) -> None:
        super().__init__(f"Access token lacks the required scope {scope}")
        self.scope = scope


class OperatorAccount(AuthorizationError):
    """An access token that does not show its holder is someone other than an operator.

    Operators and the people agents act for hold disjoint roles, which is what keeps a person from
    approving their own agent's proposal whatever subject the realm gives them in each client.
    """

    def __init__(self, *, roles_shown: bool) -> None:
        super().__init__(
            "This account decides on proposals, so no agent can act under it. Use an account "
            "without the operator role."
            if roles_shown
            else "The access token does not list its holder's roles, so the gateway cannot tell "
            "that they do not decide on proposals."
        )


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


class NotSearched(ProxyError):
    """The integration could not be called, so nothing was searched. The message names the
    integration as people know it."""

    template = (
        "{integration} cannot be called right now, so nothing was searched. Search again later."
    )

    def __init__(self, integration: str) -> None:
        super().__init__(self.template.format(integration=integration))
        self.integration = integration


class NotSearchedCredentialRefused(NotSearched):
    """The integration refused the gateway's credential, so nothing was searched."""

    template = (
        "{integration} refused the gateway's credential, so nothing was searched. Somebody has to "
        "fix the credential; searching again sooner does not help."
    )


class NotSearchedRateLimited(NotSearched):
    """The integration's rate limiter refused the request, so nothing was searched."""

    template = "{integration}'s rate limit is reached, so nothing was searched. Search again later."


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
