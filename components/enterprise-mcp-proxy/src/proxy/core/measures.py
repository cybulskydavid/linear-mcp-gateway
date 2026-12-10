"""What a pilot measures about the decisions the gateway asked people to make.

Read from the audit trail rather than from the operations table: an expired proposal is deleted
from the table when the same request is proposed again, while the trail keeps every event.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from proxy.core.audit import OperationEvents
from proxy.models import DecisionSummary


def event_types(names: OperationEvents) -> tuple[str, ...]:
    """The events `summarize` reads, by the names the audit trail gives them."""
    return (
        names.proposed,
        names.approved,
        names.rejected,
        names.executed,
        names.reconciled,
        names.existing_case,
    )


def nearest_rank(values: Sequence[float], share: float) -> float | None:
    """The smallest value at least `share` of the values do not exceed, or None for none.

    Nearest rank rather than interpolation: every figure reported is a time some decision
    actually took.
    """
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def summarize(
    events: Iterable[dict[str, Any]],
    *,
    names: OperationEvents,
    open_approval_ids: set[str],
    since: datetime,
    until: datetime,
) -> DecisionSummary:
    """Summarize the proposals made in `[since, until]` and the decisions taken on them.

    A proposal belongs to the window it was made in, and its decision and its issue count with
    it. A retry records the proposal again, so it was made when its id was first recorded, which
    may be before the window. A duplicate prevented is counted in the window it was prevented in,
    and once for a run however often that run asks again.

    `events` are audit events of the types `event_types(names)` gives, in the order they were
    recorded: all from `since` on, and for every proposal among them its earlier recordings too.
    """
    made: dict[str, datetime] = {}
    decided: dict[str, tuple[str, datetime]] = {}
    created: set[str] = set()
    prevented: set[tuple[str | None, str]] = set()
    for event in events:
        at = event["created_at"]
        approval_id = event["details"].get("approval_request_id", "")
        kind = event["event_type"]
        if kind == names.proposed:
            made.setdefault(approval_id, at)
        elif not since <= at <= until:
            continue
        elif kind in (names.approved, names.rejected):
            # The outcome is the last decision, so a withdrawn approval counts as a rejection;
            # the time is to the first, which is when somebody first answered the proposal.
            first_at = decided[approval_id][1] if approval_id in decided else at
            decided[approval_id] = (kind, first_at)
        elif kind in (names.executed, names.reconciled):
            created.add(approval_id)
        elif kind == names.existing_case:
            prevented.add((event.get("run_id"), approval_id))

    proposed = {key: at for key, at in made.items() if since <= at <= until}
    outcomes = {key: decided[key] for key in proposed if key in decided}
    approved = sum(1 for kind, _ in outcomes.values() if kind == names.approved)
    rejected = len(outcomes) - approved
    still_open = len((proposed.keys() & open_approval_ids) - outcomes.keys())
    waits = [(at - proposed[key]).total_seconds() for key, (_, at) in outcomes.items()]
    return DecisionSummary(
        since=since,
        until=until,
        proposals=len(proposed),
        approved=approved,
        rejected=rejected,
        open=still_open,
        expired_undecided=len(proposed) - len(outcomes) - still_open,
        rejection_rate=rejected / len(outcomes) if outcomes else None,
        decision_seconds_median=nearest_rank(waits, 0.5),
        decision_seconds_p90=nearest_rank(waits, 0.9),
        duplicates_prevented=len(prevented),
        issues_created=len(proposed.keys() & created),
    )
