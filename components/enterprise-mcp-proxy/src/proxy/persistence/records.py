"""The records the store reads and writes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, computed_field, field_validator


class OperationState(StrEnum):
    """The states one operation moves through, mirrored by the table's CHECK constraint."""

    pending_approval = "pending_approval"
    approved = "approved"
    executing = "executing"
    unknown = "unknown"
    completed = "completed"
    rejected = "rejected"
    # Its outcome was never known, and an operator ended it without an issue. Nothing retries it.
    closed = "closed"


# The columns `operations` and `past_proposals` share, in one order for copying between them.
OPERATION_COLUMNS = (
    "idempotency_key, approval_request_id, caller_id, tool_name, request_hash, request, "
    "expires_at, used_at, approver_id, justification, approved_at, rejected_at, state, "
    "response, created_at, target_id"
)

# Read with every operation: whether its expiry has passed by the database's clock. Every replica
# judges expiry by that one clock, never by its own, whose time may differ from another's.
PAST_EXPIRY = "(expires_at IS NULL OR expires_at <= now()) AS past_expiry"

# The proposal under an approval id, also one that was set aside since, into `past_proposals`.
PROPOSAL_BY_APPROVAL_ID = (
    f"SELECT {OPERATION_COLUMNS}, NULL::timestamptz AS replaced_at, {PAST_EXPIRY} "
    "FROM operations WHERE approval_request_id = :approval_id "
    "UNION ALL "
    f"SELECT {OPERATION_COLUMNS}, replaced_at, {PAST_EXPIRY} FROM past_proposals "
    "WHERE approval_request_id = :approval_id"
)


class StoredOperation(BaseModel):
    """One `operations` row.

    The service reads operations through this model rather than through string keys, so a
    renamed column fails here instead of silently reading `None` somewhere else.
    """

    model_config = ConfigDict(frozen=True)

    idempotency_key: str
    approval_request_id: str | None = None
    caller_id: str
    tool_name: str
    request_hash: str
    request: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    expires_at: datetime | None = None
    used_at: datetime | None = None
    approver_id: str | None = None
    justification: str | None = None
    approved_at: datetime | None = None
    rejected_at: datetime | None = None
    state: OperationState
    created_at: datetime
    # The id its target is created under, which also finds it: for an issue, its UUID. Every
    # operation answering one source case has the same, so Linear refuses a second issue for it.
    target_id: str
    # When it was set aside: the same request was proposed again, or a backup was restored.
    replaced_at: datetime | None = None
    # Whether its expiry had passed when it was read, by the database's clock (`PAST_EXPIRY`).
    past_expiry: bool

    @field_validator("request", "response", mode="before")
    @classmethod
    def objects_only(cls, value: Any) -> Any:
        """A stored value that is not an object reads as none, so one damaged operation shows as
        unreadable rather than keeping every other from being listed."""
        return value if isinstance(value, dict) else None

    @property
    def expired(self) -> bool:
        """Whether it can no longer be decided or executed: it was set aside, or its expiry had
        passed when it was read. One without an expiry never could be."""
        return self.replaced_at is not None or self.past_expiry

    @computed_field
    @property
    def status(self) -> str:
        """Where it stands for a person: its state, or `expired` once nothing can come of it.

        Expiry changes no row, so an undecided or unexecuted proposal keeps its state after it.
        """
        open_until_expiry = self.state in (OperationState.pending_approval, OperationState.approved)
        return "expired" if open_until_expiry and self.expired else self.state.value

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> StoredOperation:
        return cls(**row)


@dataclass(frozen=True)
class SourceCaseKey:
    """One source case, as the caller who raised it and where it would be answered: for an issue,
    the Linear team.

    Scoped like an operation key: the same case raised by another caller, or bound for another
    team, is a different case.
    """

    caller_id: str
    target_scope: str
    system: str
    case_id: str

    def as_parameters(self) -> dict[str, str]:
        return asdict(self)


# Approved and not carried out yet, or sent to Linear with no result recorded.
Unfinished = Literal["approved", "in_flight"]


class AttentionReason(StrEnum):
    """Why an operation is waiting on an operator, as the notification telling them says."""

    # A proposal still open to a decision.
    awaiting_decision = "awaiting_decision"
    # An approval nothing has carried out: Linear could not be called when it was given.
    not_executed = "not_executed"
    # An outcome nobody knows: Linear's answer was lost, or a stop cut the call off.
    needs_reconciliation = "needs_reconciliation"


@dataclass(frozen=True)
class AttentionWindow:
    """What counts as waiting on an operator, by the monitor's clock: an approval given before
    `unexecuted_before` that nothing has claimed, and an execution claimed before `stuck_before`
    that never finished."""

    unexecuted_before: datetime
    stuck_before: datetime


@dataclass(frozen=True)
class Attention:
    """One operation an operator has to act on, and why."""

    approval_request_id: str
    # The name of its kind of operation, which it is stored under.
    kind: str
    # Whether the gateway that read it carries out that kind.
    served: bool
    reason: AttentionReason
    # What a notification about it is recorded and postponed under: its reason, or for a kind the
    # gateway does not carry out, a notice of its own. A gateway that carries out that kind still
    # owes the operator its own notice, and is not held back by the other's.
    delivery_key: str
    caller_id: str
    expires_at: datetime | None
    # Whether that expiry had passed when it was read, by the database's clock.
    expired: bool


@dataclass(frozen=True)
class IntegrationBackoff:
    """Why nothing calls an integration until `retry_at`, shared by every replica.

    `refusal` names the error the next caller is answered with; `credential_refusals` counts the
    credential refusals in a row, which lengthen the next wait.
    """

    refusal: str | None
    retry_at: datetime | None
    credential_refusals: int
    # Whether `retry_at` had not come when it was read, by the database's clock.
    held: bool
