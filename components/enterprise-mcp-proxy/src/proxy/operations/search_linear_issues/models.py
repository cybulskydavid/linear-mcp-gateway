"""What an agent asks of a search, and what it gets."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

from proxy.core.runs import RunId
from proxy.integrations.linear.models import LinearIssue
from proxy.shared.validation import READABLE, READABLE_TEXT

SearchQuery = Annotated[
    str, Field(min_length=1, max_length=300, pattern=r"\S", description=READABLE_TEXT), READABLE
]
SearchLimit = Annotated[int, Field(ge=1, le=20)]


class SearchLinearIssuesRequest(BaseModel):
    """Request payload for read-only issue search."""

    run_id: RunId
    query: SearchQuery
    limit: SearchLimit = 5


class SearchLinearIssuesResponse(BaseModel):
    """Response payload for read-only issue search."""

    trace_id: str
    issues: list[LinearIssue]
