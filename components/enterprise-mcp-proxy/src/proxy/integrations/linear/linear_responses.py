"""Validate Linear GraphQL responses and recognize explicit service refusals."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx2
from pydantic import BaseModel, Field, HttpUrl, StrictBool

from proxy.integrations.linear.errors import LinearGraphQLResponseError, LinearRateLimited


class _Team(BaseModel):
    id: UUID


class LinearIssueResponse(BaseModel):
    id: UUID
    identifier: str = Field(min_length=1)
    title: str = Field(min_length=1)
    priority: int = Field(ge=0, le=4)
    url: HttpUrl
    # Only the reconciliation lookup requests the description to check the operation marker.
    description: str | None = None
    team: _Team


class IssueSearchResult(BaseModel):
    nodes: list[LinearIssueResponse]


class IssueCreateResult(BaseModel):
    success: StrictBool
    issue: LinearIssueResponse | None = None


def _json(response: httpx2.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _errors_in(payload: Any) -> list[dict[str, Any]]:
    """The GraphQL errors of an answer, or none if any part of them cannot be read."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list) or not all(isinstance(e, dict) for e in errors):
        return []
    return errors


def _answer(error: Exception) -> Any:
    """What Linear answered the request itself with, or None if it did not."""
    if isinstance(error, LinearGraphQLResponseError):
        return error.payload
    if isinstance(error, httpx2.HTTPStatusError) and error.response.status_code in (400, 422):
        return _json(error.response)
    return None


def graphql_errors(error: Exception) -> list[dict[str, Any]]:
    """The GraphQL errors Linear answered with, or none if it did not answer the request itself."""
    return _errors_in(_answer(error))


def graphql_error_extension(error: Mapping[str, object], key: str) -> object:
    """Read an extension value when Linear returned the expected object."""
    extensions = error.get("extensions")
    return extensions.get(key) if isinstance(extensions, dict) else None


# How Linear says it has no such issue. It documents no code for that, so any other wording counts
# as a failed lookup, and `proxy.linear_check` shows how a real team words it.
_NOT_FOUND = re.compile(r"entity not found(\s*[:-]\s*issue\b.*)?\.?", re.I | re.S)


def is_issue_not_found(error: Exception) -> bool:
    """Whether the answer is that the issue asked for was not found, and nothing else.

    GraphQL can answer in part: an issue with an error for one of its fields. So the error has to be
    the issue's own, by its path, and the answer must hold nothing of one.
    """
    answer = _answer(error)
    errors = _errors_in(answer)
    data = answer.get("data") if isinstance(answer, dict) else None
    nothing = data is None or data == {"issue": None}
    return (
        bool(errors)
        and nothing
        and all(
            e.get("path") == ["issue"] and _NOT_FOUND.fullmatch(str(e.get("message")))
            for e in errors
        )
    )


def _rate_limited(response: httpx2.Response) -> LinearRateLimited | None:
    """The refusal of Linear's rate limiter, if the answer is certainly that.

    It documents status 429 with the error code `RATELIMITED`, and `Retry-After` in seconds. A 429
    without that code can come from something in between that had passed the request on.
    """
    if response.status_code != 429:  # noqa: PLR2004 - HTTP 429, Linear's rate limit
        return None
    payload = _json(response)
    errors = _errors_in(payload)
    codes = [graphql_error_extension(error, "code") for error in errors]
    if not codes or any(code != "RATELIMITED" for code in codes) or payload.get("data") is not None:
        return None
    asked = response.headers.get("Retry-After", "").strip()
    return LinearRateLimited(float(asked) if asked.isascii() and asked.isdigit() else None)


def graphql_data(response: httpx2.Response) -> dict[str, Any]:
    """Return the GraphQL data or raise for an unsuccessful response."""
    limited = _rate_limited(response)
    if limited is not None:
        raise limited
    response.raise_for_status()
    payload = _json(response)
    if (
        not isinstance(payload, dict)
        or "errors" in payload
        or not isinstance(payload.get("data"), dict)
    ):
        raise LinearGraphQLResponseError(payload)
    return payload["data"]
