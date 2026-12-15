"""Names in the schema that say nothing of Linear, ahead of operations that reach other services.

- `operations.linear_issue_id` and `past_proposals.linear_issue_id` become `target_id`: the id the
  operation's target is created under.
- `source_cases.linear_team_id` becomes `target_scope`: where the case would be answered.
- `linear_backoff`, one row, becomes `integration_backoff`, one row for each integration, keyed by
  its name. The row stored before is Linear's.
- `tool_name` loses its default of `create_linear_issue` in both operation tables: the gateway
  names the tool of every operation it stores.

Every row keeps its values. The renames and the dropped defaults change no row, so the audit
triggers, which see changes of rows only, stay enabled; `past_proposals` keeps every value under
the new column name. The replicas are stopped while it runs, so no code reads the old names.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPERATION_TABLES = ("operations", "past_proposals")


def upgrade() -> None:
    for table in _OPERATION_TABLES:
        op.execute(f"ALTER TABLE {table} RENAME COLUMN linear_issue_id TO target_id")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN tool_name DROP DEFAULT")
    op.execute("ALTER TABLE source_cases RENAME COLUMN linear_team_id TO target_scope")

    op.execute("ALTER TABLE linear_backoff RENAME TO integration_backoff")
    op.execute("ALTER TABLE integration_backoff ADD COLUMN integration TEXT")
    op.execute("UPDATE integration_backoff SET integration = 'linear'")
    op.execute("ALTER TABLE integration_backoff DROP COLUMN id")
    op.execute(
        "ALTER TABLE integration_backoff "
        "ADD CONSTRAINT integration_backoff_pkey PRIMARY KEY (integration)"
    )


def downgrade() -> None:
    # Going down keeps Linear's hold and loses any other integration's.
    op.execute("DELETE FROM integration_backoff WHERE integration <> 'linear'")
    op.execute("ALTER TABLE integration_backoff DROP CONSTRAINT integration_backoff_pkey")
    op.execute("ALTER TABLE integration_backoff ADD COLUMN id INTEGER")
    op.execute("UPDATE integration_backoff SET id = 1")
    op.execute("ALTER TABLE integration_backoff DROP COLUMN integration")
    op.execute(
        "ALTER TABLE integration_backoff ADD CONSTRAINT linear_backoff_pkey PRIMARY KEY (id)"
    )
    op.execute(
        "ALTER TABLE integration_backoff ADD CONSTRAINT linear_backoff_single_row CHECK (id = 1)"
    )
    op.execute("ALTER TABLE integration_backoff RENAME TO linear_backoff")

    op.execute("ALTER TABLE source_cases RENAME COLUMN target_scope TO linear_team_id")
    for table in _OPERATION_TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN tool_name SET DEFAULT 'create_linear_issue'")
        op.execute(f"ALTER TABLE {table} RENAME COLUMN target_id TO linear_issue_id")
