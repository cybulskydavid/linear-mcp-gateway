"""What a pilot measures about the decisions the gateway asked people to make.

Counted by the database from the audit trail rather than from the operations table: an expired
proposal is deleted from the table when the same request is proposed again, while the trail keeps
every event.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from proxy.core.audit import OperationEvents


class DecisionSummary(BaseModel):
    """How the decisions on proposals made in one window went.

    Counted by the window a proposal was made in; a decision or an issue counts with its
    proposal. Times are from a proposal to its decision, not from the alert behind it, which the
    gateway never sees.
    """

    since: datetime
    # When the report was read. The window has no end: what the database held then is counted.
    until: datetime
    proposals: int
    approved: int
    rejected: int
    # Still waiting, and still possible to decide.
    open: int
    expired_undecided: int
    # Rejected out of decided: the share of proposals an operator had to turn down.
    rejection_rate: float | None
    decision_seconds_median: float | None
    decision_seconds_p90: float | None
    # Runs told of the operation that already answers their source case, instead of proposing
    # another. A run that asks again is counted once.
    duplicates_prevented: int
    # Proposals whose operation was carried out, executed or reconciled: issues created, for the
    # creation. Each kind's report names them.
    carried_out: int


def event_types(names: OperationEvents) -> tuple[str, str, str, str, str, str]:
    """The events the report counts, by the names the audit trail gives them, in the order
    `ProxyStore.measure_decisions` takes them."""
    return (
        names.proposed,
        names.approved,
        names.rejected,
        names.executed,
        names.reconciled,
        names.existing_case,
    )
