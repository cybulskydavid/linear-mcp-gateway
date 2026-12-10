"""Data returned by the Linear adapters."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AdapterIssue:
    """Normalized issue payload returned by adapter implementations."""

    issue_id: str
    title: str
    priority: int
    # The backend's own id for the issue, which stays the same whatever people edit.
    uuid: str | None = None
    url: str | None = None
    description: str | None = None
    team_id: str | None = None
