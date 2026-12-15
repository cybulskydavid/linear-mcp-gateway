"""The audit triggers fire in every session, replication mode included.

A trigger as revision 0004 created it does not fire while `session_replication_role` is `replica`,
so a superuser's session in that mode could change or delete the audit trail with the trigger in
place. `ENABLE ALWAYS` closes that.

A trigger sees changes of rows only. `ALTER TABLE` and `DROP TABLE` can still rewrite or remove the
trail, so a revision that alters an audit table is reviewed as one that could rewrite it. One that
disables a trigger around a backfill enables it again with `ENABLE ALWAYS TRIGGER`.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("run_events", "past_proposals")


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {table}_append_only")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE TRIGGER {table}_append_only")
