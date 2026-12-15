"""How an agent's OAuth access token is checked, and the challenge that tells a client how to
get one. The HTTP guard and dependencies that use it are `proxy.interfaces.bearer`."""

from __future__ import annotations

import anyio
import httpx2
import jwt

from proxy.identity.errors import (
    AuthenticationError,
    IdentityProviderUnavailable,
    InsufficientScope,
    OperatorAccount,
)
from proxy.identity.oidc import IssuerKeys, OidcError, ProviderUnavailable, claim_at
from proxy.identity.persons import CallerIdentity, person_name
from proxy.observability.outbound import outbound_client
from proxy.settings import ProxySettings


def _unauthorized(detail: str, authorization: str | None) -> AuthenticationError:
    return AuthenticationError(detail, credential_presented=bool(authorization))


def bearer_token(authorization: str | None) -> str | None:
    """Return the token from an `Authorization: Bearer <token>` header, or None."""
    scheme, _, token = (authorization or "").partition(" ")
    return token if scheme.lower() == "bearer" and token else None


class AccessTokenVerifier:
    """Checks OAuth access tokens the way the MCP authorization specification asks a server to.

    A token is accepted only when the configured authorization server signed it with a key it
    publishes, it has not expired, and it was issued for this gateway: its audience is the
    gateway's canonical resource identifier. A token issued for anything else, an ID token
    included, is refused. It must also carry the gateway's scope.

    Nor is it an operator's. The token lists its holder's roles where an operator's ID token lists
    theirs, and the operator role is not among them; a token that lists none is refused, since it
    cannot show that. A realm may give one person a different subject in each client, so
    comparing names cannot keep a person from approving their own agent's proposal. Roles can.
    """

    def __init__(
        self, settings: ProxySettings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        self._issuer = settings.oauth_issuer
        self._resource = settings.oauth_resource
        self._scope = settings.oauth_scope
        self._role_claim = settings.oidc_role_claim
        self._operator_role = settings.oidc_operator_role
        self._http = outbound_client(10.0, transport=transport)
        self._keys = IssuerKeys(self._issuer, self._http)

    def close(self) -> None:
        self._http.close()

    def caller(self, token: str) -> CallerIdentity:
        try:
            claims = self._keys.verify(
                token, audience=self._resource, required=("exp", "iss", "aud", "sub")
            )
        except ProviderUnavailable:
            raise IdentityProviderUnavailable() from None
        except (jwt.PyJWTError, httpx2.HTTPError, OidcError, ValueError, KeyError, TypeError):
            raise AuthenticationError("invalid token", credential_presented=True) from None
        if self._scope not in str(claims.get("scope", "")).split():
            raise InsufficientScope(self._scope)
        roles = claim_at(claims, self._role_claim)
        if not isinstance(roles, list):
            raise OperatorAccount(roles_shown=False)
        if self._operator_role in roles:
            raise OperatorAccount(roles_shown=True)
        name = person_name("oauth", self._issuer, str(claims["sub"]))
        return CallerIdentity(user_id=name)


class AgentAuthenticator:
    """Who is calling as an agent, by an OAuth access token.

    An OAuth caller is the token's issuer and subject: the person who authorized the host, or the
    service account of a client that has no person. The tool-call budget, the audit trail and
    the proposals are theirs, across every host they use, and their access can be withdrawn at the
    authorization server without touching anyone else's.
    """

    def __init__(
        self, settings: ProxySettings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        # The scope every accepted token carries.
        self.scope = settings.oauth_scope
        self._verifier = AccessTokenVerifier(settings, transport)
        self.resource_metadata_url = (
            f"{settings.public_base_url}/.well-known/oauth-protected-resource/mcp"
        )

    def close(self) -> None:
        self._verifier.close()

    def authenticate(self, authorization: str | None) -> CallerIdentity:
        """The caller a request's `Authorization` header proves, or the refusal to send.

        A missing or invalid credential raises `AuthenticationError`, rendered as 401 with a
        `WWW-Authenticate` challenge. A valid access token without the gateway's scope raises
        `InsufficientScope`, and an operator's, or one that does not show it is not, raises
        `OperatorAccount`; both are rendered as 403.
        """
        if not authorization:
            raise _unauthorized("missing authorization header", authorization)
        token = bearer_token(authorization)
        if token is None:
            raise _unauthorized("invalid authorization scheme", authorization)
        return self._verifier.caller(token)

    def challenge(self, error: AuthenticationError | InsufficientScope) -> str:
        """The `WWW-Authenticate` value for a 401, or for a 403 that names the missing scope.

        RFC 6750: omit the error code when the request carried no credential at all, so a first
        contact is told how to authenticate rather than what it got wrong. Every challenge points
        at the protected resource metadata and names the scope, as the MCP authorization
        specification asks.
        """
        parameters: list[str] = []
        if isinstance(error, InsufficientScope):
            parameters.append('error="insufficient_scope"')
        elif error.credential_presented:
            parameters.append('error="invalid_token"')
        parameters.append(f'scope="{self.scope}"')
        parameters.append(f'resource_metadata="{self.resource_metadata_url}"')
        return "Bearer " + ", ".join(parameters)

    async def authenticate_async(self, authorization: str | None) -> CallerIdentity:
        """`authenticate` in a worker thread, since it may reach the authorization server."""
        return await anyio.to_thread.run_sync(self.authenticate, authorization)
