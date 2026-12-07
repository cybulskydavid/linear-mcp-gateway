"""Writing the audit trail, and the names its events are written and reported under."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from proxy.storage import StoreTransaction

# What can happen to one creation. `measures` reports on some of these by name.
PROPOSED = "tool.create_linear_issue.approval_required"
EXISTING_CASE = "tool.create_linear_issue.existing_case"
APPROVED = "tool.create_linear_issue.approved"
REJECTED = "tool.create_linear_issue.rejected"
EXECUTED = "tool.create_linear_issue.executed"
NOT_SENT = "tool.create_linear_issue.not_sent"
UNKNOWN = "tool.create_linear_issue.unknown"
RECONCILED = "tool.create_linear_issue.reconciled"
CLOSED = "tool.create_linear_issue.closed"
SENT_AFTER_CLOSING = "tool.create_linear_issue.sent_after_closing"
REPLAYED = "tool.create_linear_issue.idempotent_replay"


def trace_id(run_id: str) -> str:
    return f"trace-{hashlib.sha256(run_id.encode('utf-8')).hexdigest()[:16]}"


def record_event(
    into: StoreTransaction,
    event_type: str,
    *,
    run_id: str,
    caller_id: str,
    details: Mapping[str, str | None],
    protocol_version: str | None = None,
) -> None:
    """Append one audit event, in the transaction of the change it records.

    Events caused by an MCP request record the protocol version that request declared. Operator
    decisions, and what the gateway does on its own, carry none.
    """
    if protocol_version is not None:
        details = {**details, "protocol_version": protocol_version}
    into.append_event(
        run_id=run_id,
        trace_id=trace_id(run_id),
        caller_id=caller_id,
        event_type=event_type,
        details=dict(details),
    )
