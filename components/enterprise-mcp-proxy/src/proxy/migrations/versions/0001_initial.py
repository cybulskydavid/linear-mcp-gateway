"""The gateway's state: operations, the audit trail, source cases, notifications and budgets.

Revision ID: 0001
Revises:
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATES = ", ".join(
    f"'{state}'"
    for state in (
        "pending_approval",
        "approved",
        "executing",
        "unknown",
        "completed",
        "rejected",
        "closed",
    )
)


def _when(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _operation_columns() -> list[sa.Column]:
    return [
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("approval_request_id", sa.Text),
        sa.Column("caller_id", sa.Text, nullable=False),
        sa.Column("tool_name", sa.Text, nullable=False, server_default="create_linear_issue"),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("request", JSONB),
        _when("expires_at"),
        _when("used_at"),
        sa.Column("approver_id", sa.Text),
        sa.Column("justification", sa.Text),
        _when("approved_at"),
        _when("rejected_at"),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("response", JSONB),
        _when("created_at", nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "operations",
        *_operation_columns(),
        sa.PrimaryKeyConstraint("idempotency_key"),
        sa.UniqueConstraint("approval_request_id"),
        sa.CheckConstraint(f"state IN ({_STATES})", name="operations_state"),
    )
    # The operator's queue reads pending proposals oldest first.
    op.create_index("operations_by_state", "operations", ["state", "created_at"])

    # Proposals that expired and were made again, or were set aside after a restore, as operators
    # saw them. Rows are only ever added; nothing executes or decides from here.
    op.create_table(
        "past_proposals",
        *_operation_columns(),
        _when("replaced_at", nullable=False),
        sa.PrimaryKeyConstraint("approval_request_id"),
    )

    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("run_id", sa.Text, nullable=False),
        sa.Column("trace_id", sa.Text, nullable=False),
        sa.Column("caller_id", sa.Text, nullable=False),
        sa.Column("event_type", sa.Text, nullable=False),
        sa.Column("details", JSONB, nullable=False),
        _when("created_at", nullable=False),
    )
    # The pilot's summary reads a few event types over a window of time.
    op.create_index("run_events_by_type_and_time", "run_events", ["event_type", "created_at"])
    # A trail is read for one run and one caller, in order.
    op.create_index("run_events_by_run_and_caller", "run_events", ["run_id", "caller_id", "id"])

    # Which operation answers a case in another system. Rebinding is the service's call, made only
    # when the bound operation can no longer execute.
    op.create_table(
        "source_cases",
        sa.Column("caller_id", sa.Text, nullable=False),
        sa.Column("linear_team_id", sa.Text, nullable=False),
        sa.Column("source_system", sa.Text, nullable=False),
        sa.Column("source_case_id", sa.Text, nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        _when("bound_at", nullable=False),
        sa.PrimaryKeyConstraint("caller_id", "linear_team_id", "source_system", "source_case_id"),
    )

    # What the on-call operator has been told needs them, and why. Written only once the
    # notification was delivered, so one that failed is sent again.
    op.create_table(
        "notifications",
        sa.Column("approval_request_id", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        _when("notified_at", nullable=False),
        sa.PrimaryKeyConstraint("approval_request_id", "reason"),
    )
    # When a notification its receiver refused is to be tried again.
    op.create_table(
        "notification_attempts",
        sa.Column("approval_request_id", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("failures", sa.Integer, nullable=False),
        _when("next_attempt_at", nullable=False),
        sa.PrimaryKeyConstraint("approval_request_id", "reason"),
    )

    # Each caller's tool-call budget, a token bucket shared by every replica.
    op.create_table(
        "tool_call_budgets",
        sa.Column("caller_id", sa.Text, primary_key=True),
        sa.Column("tokens", sa.Float, nullable=False),
        _when("updated_at", nullable=False),
    )

    # Until when no replica calls Linear, after it refused the credential or rate limited one.
    op.create_table(
        "linear_backoff",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("refusal", sa.Text),
        _when("retry_at"),
        sa.Column("credential_refusals", sa.Integer, nullable=False, server_default="0"),
        sa.CheckConstraint("id = 1", name="linear_backoff_single_row"),
    )
    op.execute("INSERT INTO linear_backoff (id) VALUES (1)")


def downgrade() -> None:
    for table in (
        "linear_backoff",
        "tool_call_budgets",
        "notification_attempts",
        "notifications",
        "source_cases",
        "run_events",
        "past_proposals",
        "operations",
    ):
        op.drop_table(table)
