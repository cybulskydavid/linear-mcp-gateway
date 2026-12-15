"""How governance failures, and requests the routes cannot parse, become HTTP.

For the REST routes, the operator's pages and the MCP mount's guard.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, get_args

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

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


# The gateway's own message for each error type the routes' parameters can fail with. Pydantic's
# can quote what was sent, as a UUID's does ("found `s` at 1"), so none of them is used.
_MESSAGE_FIXED = {
    "missing": "Field required",
    "int_parsing": "Input should be a valid integer, unable to parse string as an integer",
    "uuid_parsing": "Input should be a valid UUID",
}
# A limit the route declares, read from Pydantic's `ctx` under its name, and shown only if it is a
# number.
_MESSAGE_BOUNDED = {
    "less_than_equal": ("le", "Input should be less than or equal to {}"),
    "greater_than_equal": ("ge", "Input should be greater than or equal to {}"),
}
_MESSAGE_OTHERWISE = "Input is not valid here"
# Where in the request FastAPI found the value: the first part of every place.
_SOURCES = frozenset({"path", "query", "header", "cookie", "body"})


def handle_validation_error(request: Request, error: Exception) -> JSONResponse:
    """Answer a request the routes cannot parse with FastAPI's 422, without what was sent.

    FastAPI's own answer repeats each value it refused (`input`, and `ctx`), some of Pydantic's
    messages quote it, and a place (`loc`) can hold a key the caller named: a field a model
    forbids, or a key of a mapping. Each refusal keeps its type, its place as far as the route
    declares it, and a message of the gateway's own, which holds at most a limit the route
    declares.
    """
    if not isinstance(error, RequestValidationError):
        raise error
    declared = _declared_names(request.scope.get("route"))
    return JSONResponse(
        {"detail": [_refusal(refused, declared) for refused in error.errors()]},
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


def _refusal(refused: Mapping[str, Any], declared: frozenset[str]) -> dict[str, Any]:
    kind = str(refused["type"])
    return {"type": kind, "loc": _place(refused["loc"], declared), "msg": _message(kind, refused)}


def _message(kind: str, refused: Mapping[str, Any]) -> str:
    if kind in _MESSAGE_FIXED:
        return _MESSAGE_FIXED[kind]
    if kind in _MESSAGE_BOUNDED:
        name, template = _MESSAGE_BOUNDED[kind]
        bound = refused.get("ctx", {}).get(name)
        if isinstance(bound, int | float) and not isinstance(bound, bool):
            return template.format(bound)
    return _MESSAGE_OTHERWISE


def _place(loc: Sequence[str | int], declared: frozenset[str]) -> list[str | int]:
    """The place, up to its first part the route does not declare, which the caller named."""
    place: list[str | int] = []
    for part in loc:
        known = part in _SOURCES if not place else part in declared
        if not (isinstance(part, int) or known):
            break
        place.append(part)
    return place


def _declared_names(route: object) -> frozenset[str]:
    """The names a route declares: its parameters, its dependencies', and their models' fields."""
    if not isinstance(route, APIRoute):
        return frozenset()
    names: set[str] = set()
    types: list[Any] = []
    dependants = [route.dependant]
    while dependants:
        dependant = dependants.pop()
        dependants.extend(dependant.dependencies)
        for parameter in (
            *dependant.path_params,
            *dependant.query_params,
            *dependant.header_params,
            *dependant.cookie_params,
            *dependant.body_params,
        ):
            names.update((parameter.name, parameter.alias))
            types.append(parameter.field_info.annotation)
    seen: set[type[BaseModel]] = set()
    while types:
        declared = types.pop()
        if not (isinstance(declared, type) and issubclass(declared, BaseModel)):
            types.extend(get_args(declared))
        elif declared not in seen:
            seen.add(declared)
            for name, field in declared.model_fields.items():
                names.update(alias for alias in (name, field.alias) if alias)
                types.append(field.annotation)
    return frozenset(names)
