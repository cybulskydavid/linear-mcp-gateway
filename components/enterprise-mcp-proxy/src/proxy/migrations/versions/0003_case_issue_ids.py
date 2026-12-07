"""The issue id each operation creates its issue under, stored rather than derived when it is sent.

From this revision every operation answering one source case gives its issue the same id, so
Linear refuses a second issue for the case, also when an operation closed without one still sends
its request. Operations stored before keep the id they were sent with, or would have been: one
derived from their own key.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("operations", "past_proposals")


def _sent_with(idempotency_key: str) -> str:
    """The id every operation gave its issue before this revision, as the gateway derived it."""
    digest = hashlib.sha256(b"linear-issue\n" + idempotency_key.encode("utf-8")).digest()
    return str(UUID(bytes=digest[:16], version=4))


def upgrade() -> None:
    connection = op.get_bind()
    for table in _TABLES:
        op.add_column(table, sa.Column("linear_issue_id", sa.Text, nullable=True))
        keys = connection.execute(sa.text(f"SELECT DISTINCT idempotency_key FROM {table}"))
        for (key,) in keys.all():
            connection.execute(
                sa.text(
                    f"UPDATE {table} SET linear_issue_id = :issue_id WHERE idempotency_key = :key"
                ),
                {"issue_id": _sent_with(key), "key": key},
            )
        op.alter_column(table, "linear_issue_id", nullable=False)


def downgrade() -> None:
    # A gateway before this revision derives the id from the operation key, so it looks up an
    # operation stored since under an id it was never sent with. Settle those before going back.
    for table in _TABLES:
        op.drop_column(table, "linear_issue_id")
