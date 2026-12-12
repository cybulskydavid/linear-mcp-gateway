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
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from opentelemetry import trace
from pydantic import BaseModel

from proxy.persistence import StoreTransaction

# A trail is read a page at a time, so neither the gateway nor whoever reads it ever has to take
# in a run's whole history at once, however long the run went on.
AUDIT_TRAIL_PAGE_DEFAULT = 100


AUDIT_TRAIL_PAGE_MAX = 200


# A cursor is an event id, and event ids are BIGINTs: anything past the largest one could never
# name an event, and the database cannot even bind it. `GET /trace` refuses it as invalid input.
AUDIT_TRAIL_CURSOR_MAX = 2**63 - 1


class TraceEvent(BaseModel):
    """Recorded event for run reconstruction."""

    event_id: int
    created_at: datetime
    run_id: str
    trace_id: str
    caller_id: str
    event_type: str
    details: dict[str, str]


class TraceResponse(BaseModel):
    """One page of a run's audit trail, in the order the events were recorded."""

    run_id: str
    events: list[TraceEvent]
    # Set while the trail continues: pass it back as `after` to read the next page.
    next_after: int | None = None


_logger = logging.getLogger(__name__)
_tracer = trace.get_tracer("enterprise-mcp-proxy")


@dataclass(frozen=True)
class OperationEvents:
    """What can happen to an operation of one kind, each named `tool.<kind's name>.<what>`.

    A stored event keeps the name it was recorded under, and `measures` reports on some of these by
    name, so a name here never changes: it follows the kind's name, which does not change, and not
    the name its tool is published under.
    """

    kind_name: str

    def _named(self, what: str) -> str:
        return f"tool.{self.kind_name}.{what}"

    @property
    def proposed(self) -> str:
        return self._named("approval_required")

    @property
    def existing_case(self) -> str:
        return self._named("existing_case")

    @property
    def approved(self) -> str:
        return self._named("approved")

    @property
    def rejected(self) -> str:
        return self._named("rejected")

    @property
    def executed(self) -> str:
        return self._named("executed")

    @property
    def not_sent(self) -> str:
        return self._named("not_sent")

    @property
    def unknown(self) -> str:
        return self._named("unknown")

    @property
    def reconciled(self) -> str:
        return self._named("reconciled")

    @property
    def closed(self) -> str:
        return self._named("closed")

    @property
    def sent_after_closing(self) -> str:
        return self._named("sent_after_closing")

    @property
    def replayed(self) -> str:
        return self._named("idempotent_replay")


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
