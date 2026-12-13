"""How governance failures become HTTP, for the REST routes and the MCP mount's guard."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Request, status
from fastapi.responses import JSONResponse

from proxy.core.errors import (
    ApprovalError,
    OperationConflict,
    ProposalNotFound,
    RateLimited,
    RunNotFound,
)
from proxy.identity.errors import (
    AuthenticationError,
    AuthorizationError,
    IdentityProviderUnavailable,
    InsufficientScope,
)
from proxy.operations.search_linear_issues.errors import NotSearched
from proxy.shared.errors import ProxyError

# Builds the `WWW-Authenticate` value, which depends on how the gateway is configured.
Challenge = Callable[[AuthenticationError | InsufficientScope], str]

# The one place the proxy's governance failures become HTTP. Each entry is a direct subclass of
# `ProxyError`, so every error defined under one of them is rendered without editing this table;
# an error that descends from none of them is a programming mistake and is re-raised as a 500
# rather than guessed at.
_HTTP_STATUS: tuple[tuple[type[ProxyError], int], ...] = (
    (AuthenticationError, status.HTTP_401_UNAUTHORIZED),
    (AuthorizationError, status.HTTP_403_FORBIDDEN),
    (ApprovalError, status.HTTP_403_FORBIDDEN),
    (ProposalNotFound, status.HTTP_404_NOT_FOUND),
    (RunNotFound, status.HTTP_404_NOT_FOUND),
    (OperationConflict, status.HTTP_409_CONFLICT),
    (RateLimited, status.HTTP_429_TOO_MANY_REQUESTS),
    (IdentityProviderUnavailable, status.HTTP_503_SERVICE_UNAVAILABLE),
    (NotSearched, status.HTTP_503_SERVICE_UNAVAILABLE),
)


def error_response(error: Exception, challenge: Challenge) -> JSONResponse:
    """Render a governance failure as the same `{"detail": ...}` body FastAPI uses itself."""
    for error_type, status_code in _HTTP_STATUS:
        if isinstance(error, error_type):
            headers: dict[str, str] | None = None
            if isinstance(error, AuthenticationError | InsufficientScope):
                headers = {"WWW-Authenticate": challenge(error)}
            elif isinstance(error, RateLimited):
                headers = {"Retry-After": str(error.retry_after_seconds)}
            return JSONResponse({"detail": str(error)}, status_code=status_code, headers=headers)
    raise error


def handle_proxy_error(challenge: Challenge, _: Request, error: Exception) -> JSONResponse:
    """`error_response` in the shape of a Starlette exception handler."""
    return error_response(error, challenge)
