"""Data returned by the Linear adapters, and an issue as an agent or an operator reads it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, TypeGuard

from pydantic import BaseModel, BeforeValidator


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


# Linear's priority scale: 0 is no priority, then 1, urgent, to 4, low. An operation is stored,
# hashed and sent on it, so an operation proposed before priorities had names keeps its key.
LINEAR_PRIORITY = {"none": 0, "urgent": 1, "high": 2, "medium": 3, "low": 4}
_PRIORITY_NAMES = {level: name for name, level in LINEAR_PRIORITY.items()}


def _is_number(value: object) -> TypeGuard[int]:
    """Whether a value is an integer that is not a boolean, which Python counts as one."""
    return isinstance(value, int) and not isinstance(value, bool)


def priority_name(level: object) -> str:
    """A priority on Linear's scale, by its name; anything else as it is."""
    if _is_number(level) and level in _PRIORITY_NAMES:
        return _PRIORITY_NAMES[level]
    return str(level)


def _by_name(value: object) -> object:
    """A priority Linear reports, or that a stored request holds, as the name an agent reads."""
    return priority_name(value) if _is_number(value) else value


# A priority as Linear reports it, by name. An issue somebody else created may have none.
ReportedPriority = Annotated[
    Literal["none", "urgent", "high", "medium", "low"], BeforeValidator(_by_name)
]


class LinearIssue(BaseModel):
    """Linear issue summary returned by adapters."""

    issue_id: str
    title: str
    priority: ReportedPriority
    url: str | None = None
