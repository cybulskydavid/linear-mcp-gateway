"""Writing the audit trail, and the names its events are written and reported under.

Each event is a row in `run_events`, which the gateway itself relies on, and once its transaction
commits, a span named `audit <event type>` as well, so a trace viewer such as Jaeger shows the
trail with the request that caused it. The rows are the record; the spans are a view of it, which
an exporter may drop or a sampler skip.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from functools import partial

from opentelemetry import trace

from proxy.persistence import StoreTransaction

_logger = logging.getLogger(__name__)
_tracer = trace.get_tracer("enterprise-mcp-proxy")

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


def record_event(  # noqa: PLR0913 - each part of an event is a keyword argument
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
    event_id = into.append_event(
        run_id=run_id,
        trace_id=trace_id(run_id),
        caller_id=caller_id,
        event_type=event_type,
        details=dict(details),
    )
    into.after_commit(
        partial(
            _report,
            event_id=event_id,
            event_type=event_type,
            run_id=run_id,
            caller_id=caller_id,
            details=dict(details),
        )
    )


def _report(
    *,
    event_id: int,
    event_type: str,
    run_id: str,
    caller_id: str,
    details: dict[str, str | None],
) -> None:
    """Record a committed event as a span, under the span of whatever caused it.

    Its attributes are the event's: what it was, in which run, for whom, and every detail under
    `audit.`, the operator's justification included. A failure here is logged and goes no further:
    the event is already stored, and telemetry never fails a governed request.
    """
    try:
        attributes: dict[str, str | int] = {
            f"audit.{name}": value for name, value in details.items() if value is not None
        }
        attributes |= {
            "audit.event_id": event_id,
            "audit.event_type": event_type,
            "audit.caller_id": caller_id,
            "audit.trace_id": trace_id(run_id),
            "mcp.run_id": run_id,
        }
        _tracer.start_span(f"audit {event_type}", attributes=attributes).end()
    except Exception:
        _logger.exception("Audit event %s could not be recorded as a span", event_id)
