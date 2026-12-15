"""How the agent's credential is required at HTTP: the guard in front of the MCP mount, the
dependency of the REST routes, and the caller a handler reads from what the guard proved."""

from __future__ import annotations

from typing import Any

from fastapi import Header
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.authentication import AuthCredentials
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from proxy.identity.auth import AgentAuthenticator, bearer_token
from proxy.identity.errors import (
    AuthenticationError,
    AuthorizationError,
    IdentityProviderUnavailable,
)
from proxy.identity.persons import CallerIdentity, person_of
from proxy.interfaces.http_errors import error_response

_VERIFIED_CALLER = "proxy.verified_caller"


def verified_caller(request: Any, authenticator: AgentAuthenticator) -> CallerIdentity:
    """Who sent this MCP request, checked once.

    The mount's guard leaves the identity it proved in the request's ASGI scope, which no client can
    write to, beside the header it proved it from. A handler reached any other way, or with another
    header, has its credential checked here, so none of them relies on the guard being there.
    """
    authorization = (getattr(request, "headers", None) or {}).get("authorization")
    proved = (getattr(request, "scope", None) or {}).get(_VERIFIED_CALLER)
    if proved is not None and proved[0] == authorization:
        return proved[1]
    return authenticator.authenticate(authorization)


def sdk_user(authorization: str | None, caller: CallerIdentity, scope: str) -> AuthenticatedUser:
    """The caller as the MCP SDK knows an authenticated user.

    The SDK gives a handshake-era session to the principal that opened it, and binds a sealed
    `requestState` to the principal it was sealed for. It reads that principal, `(client_id, iss,
    sub)`, from `scope["user"]` and from `auth_context_var`. Without them every request is nobody's,
    and anyone who knows a session's id may use it or end it. The principal is the gateway's
    caller, the issuer and subject the token proved, so a session is one person's, across the hosts
    they use, and nobody else's.
    """
    person = person_of(caller.user_id)
    if person is None:
        raise ValueError(f"not a verified caller: {caller.user_id!r}")
    issuer, subject = person
    token = AccessToken(
        token=bearer_token(authorization) or "",
        client_id=caller.user_id,
        scopes=[scope],
        subject=subject,
        claims={"iss": issuer},
    )
    return AuthenticatedUser(token)


class BearerAuthMiddleware:
    """Require an agent credential on every request to the mounted MCP app.

    That includes the handshake and catalog discovery, which answer before any handler runs. The
    handlers need the caller too, and take the one proved here through `verified_caller`. The
    SDK is told who it is as well, through `sdk_user`: that is what keeps a session, and a
    request's sealed state, to the caller who started it.
    """

    def __init__(self, app: ASGIApp, authenticator: AgentAuthenticator) -> None:
        self._app = app
        self._authenticator = authenticator

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        authorization = Headers(scope=scope).get("authorization")
        try:
            caller = await self._authenticator.authenticate_async(authorization)
        except (AuthenticationError, AuthorizationError, IdentityProviderUnavailable) as exc:
            # The mounted app is outside the FastAPI application's exception handlers, so this
            # renders the errors it can raise itself.
            await error_response(exc, self._authenticator.challenge)(scope, receive, send)
            return
        scope[_VERIFIED_CALLER] = (authorization, caller)
        user = sdk_user(authorization, caller, self._authenticator.scope)
        scope["user"], scope["auth"] = user, AuthCredentials(user.scopes)
        # What the SDK's `AuthContextMiddleware` would do: its handlers, and the request-state
        # boundary, read the principal from here, carried into the session's task with the message.
        reset = auth_context_var.set(user)
        try:
            await self._app(scope, receive, send)
        finally:
            auth_context_var.reset(reset)


def build_auth_dependency(authenticator: AgentAuthenticator):
    """Create a FastAPI dependency that validates an agent credential."""

    async def authenticate(authorization: str | None = Header(default=None)) -> CallerIdentity:
        return await authenticator.authenticate_async(authorization)

    return authenticate
