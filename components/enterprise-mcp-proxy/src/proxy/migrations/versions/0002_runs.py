"""Runs the gateway starts, so a run id is one it handed out rather than one a caller made up.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A run belongs to the caller it was started for. Run ids callers chose before are kept per
    # caller, since two of them may have chosen the same one.
    op.create_table(
        "runs",
        sa.Column("caller_id", sa.Text, nullable=False),
        sa.Column("run_id", sa.Text, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("caller_id", "run_id"),
    )
    # Every run that has left a trace stays usable: an agent retrying an operation it proposed
    # before this revision names the run it chose then.
    op.execute(
        "INSERT INTO runs (caller_id, run_id, started_at) "
        "SELECT caller_id, run_id, MIN(created_at) FROM run_events GROUP BY caller_id, run_id"
    )


def downgrade() -> None:
    op.drop_table("runs")
