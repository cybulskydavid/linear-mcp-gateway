"""The failures of telling who is calling: no usable credential, a provider that cannot check one
now, or a credential without the permission asked for.

Each boundary renders them in its own vocabulary: an HTTP status and challenge in
`proxy.interfaces.http_errors`, a tool or resource error in `proxy.interfaces.mcp`.
"""

from __future__ import annotations

from proxy.shared.errors import ProxyError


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
