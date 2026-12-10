"""Cursors for the operator's paged lists, ordered by time and approval id."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from uuid import UUID


def queue_cursor(since: datetime, approval_request_id: str) -> str:
    """Where the next page continues: past this time and id, by which the operations are ordered."""
    position = f"{since.isoformat()}|{approval_request_id}"
    return base64.urlsafe_b64encode(position.encode()).decode().rstrip("=")


def parse_queue_cursor(cursor: str) -> tuple[datetime, str]:
    """The position a cursor names; `ValueError` for text that is none of this gateway's."""
    position = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    made, separator, approval_id = position.partition("|")
    at = datetime.fromisoformat(made)
    if not separator or at.tzinfo is None:
        raise ValueError("not a queue cursor")
    return at.astimezone(UTC), str(UUID(approval_id))
