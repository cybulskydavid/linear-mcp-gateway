"""The database refuses to change or delete the audit trail, whoever asks.

The gateway's role already cannot. This stops the schema's owner too, so a revision or a statement
run by hand cannot rewrite `run_events` or `past_proposals` by accident. Rows stored before the
revision stay as they are. A later revision that has to fill a new column of either table disables
its trigger around that one statement, and says so in its docstring.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("run_events", "past_proposals")


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN RAISE EXCEPTION ''% is append-only: % is refused'', TG_TABLE_NAME, TG_OP "
        "USING ERRCODE = ''restrict_violation''; END'"
    )
    for table in _TABLES:
        # Once per statement, so it refuses one that would match no row as well.
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION refuse_audit_change()"
        )


def downgrade() -> None:
    # Going down leaves the trail open to whoever owns the schema.
    for table in _TABLES:
        op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
    op.execute("DROP FUNCTION refuse_audit_change()")
