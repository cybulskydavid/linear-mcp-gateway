"""How governance failures, and requests the routes cannot parse, become HTTP.

For the REST routes, the operator's pages and the MCP mount's guard.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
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


# The error types the routes' parameters can fail with whose Pydantic message says only what the
# route expected, from its declaration: a limit, a type, a missing field. Any other message can
# quote what was sent, as a UUID's does ("found `s` at 1"), and is replaced.
_MESSAGE_FROM_DECLARATION = frozenset(
    {
        "missing",
        "int_parsing",
        "int_type",
        "less_than",
        "less_than_equal",
        "greater_than",
        "greater_than_equal",
        "string_type",
        "string_too_short",
        "string_too_long",
    }
)
_MESSAGE_REPLACED = {"uuid_parsing": "Input should be a valid UUID"}
_MESSAGE_OTHERWISE = "Input is not valid here"


def handle_validation_error(_: Request, error: Exception) -> JSONResponse:
    """Answer a request the routes cannot parse with FastAPI's 422, without what was sent.

    FastAPI's own answer repeats each value it refused (`input`, and `ctx`), and some of
    Pydantic's messages quote it. Each refusal keeps its type, where it is, and a message that
    the gateway controls.
    """
    if not isinstance(error, RequestValidationError):
        raise error
    return JSONResponse(
        {"detail": [_refusal(refused) for refused in error.errors()]},
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


def _refusal(refused: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(refused["type"])
    if kind in _MESSAGE_FROM_DECLARATION:
        message = str(refused["msg"])
    else:
        message = _MESSAGE_REPLACED.get(kind, _MESSAGE_OTHERWISE)
    return {"type": kind, "loc": list(refused["loc"]), "msg": message}
