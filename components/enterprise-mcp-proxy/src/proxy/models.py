"""Pydantic models for proxy contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from proxy.shared.validation import READABLE, STORABLE

POLICY_URI = "support://policies/ticket_routing.md"
RunId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
        description="The run_id read_policy returned when it started this escalation's run.",
    ),
]
Justification = Annotated[str, Field(min_length=3, max_length=500, pattern=r"\S"), READABLE]
# An id a caller or an operator hands back, to name an approval or an issue.
ReferenceId = Annotated[str, Field(min_length=1, max_length=128), STORABLE]
# Run correlation travels in the request `_meta`, not in HTTP headers: `_meta` exists on every
# transport, so the same keys correlate a read over stdio or HTTP. Keys use this project's own
# reverse-DNS prefix, because `io.modelcontextprotocol/*` is reserved by the specification.
RUN_ID_META_KEY = "io.github.cybulskydavid/run-id"
# Carried on the native `input_required` result so a client can resume without parsing a URL.
APPROVAL_ID_META_KEY = "io.github.cybulskydavid/approval-request-id"


class PolicyResourceResponse(BaseModel):
    """Proxy response for policy resource reads."""

    # The run the read is filed under: the one it started, or the one it was given.
    run_id: str
    uri: str
    content: str
    # A digest of `content`, recorded with the read: which policy a run followed.
    version: str


class ReadPolicyRequest(BaseModel):
    run_id: RunId | None = None


class ApprovalPayload(BaseModel):
    """Approval details submitted on retry for mutating calls."""

    approval_request_id: ReferenceId


class ApprovalDecision(BaseModel):
    request_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    justification: Justification


class ReconciliationDecision(BaseModel):
    # Omitted, the issue is looked up by the id the operation gave it on creation.
    issue_id: ReferenceId | None = None


class ClosingDecision(BaseModel):
    """Ending an operation whose outcome is unknown without an issue to settle it against."""

    justification: Justification


class ReconciliationOutcome(BaseModel):
    """An unknown outcome, settled against the issue the operation had created."""

    status: Literal["completed"]
    issue_id: str
    # What the issue says now that was not approved. People edit issues; it is still the same one.
    differences: list[str]


class SourceCase(BaseModel):
    """The case in another system that a creation answers, such as one Sentry issue in one release.

    Supplied by the caller, so it is correlation, not evidence: it decides which proposals count
    as the same case, never whether one is allowed. Every creation names one, so the same incident
    proposed again, in another run or in other words, is recognised.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    system: str = Field(min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9-]*$")
    # Printable ASCII without spaces: enough for issue keys, numeric ids and `key@release`.
    case_id: str = Field(min_length=1, max_length=200, pattern=r"^[\x21-\x7e]+$")


class InputRequiredResponse(BaseModel):
    """Structured response for blocked high-risk operations."""

    status: Literal["input_required"]
    trace_id: str
    approval_request_id: str
    expires_at: datetime
    message: str
    adapter_called: Literal[False]


class ApprovedResponse(BaseModel):
    """An operator has approved this exact request, and nothing has carried it out yet."""

    status: Literal["approved"]
    trace_id: str
    approval_request_id: str
    expires_at: datetime
    message: str
    adapter_called: Literal[False]


# What an operation made, as the agent and operators are shown it: for a created issue, the issue.
MadeT = TypeVar("MadeT", bound=BaseModel)


class ApprovalOutcome(BaseModel, Generic[MadeT]):
    """Where an approved proposal stands once the gateway has tried to carry it out.

    `completed` carries the issue. Every other status says what an operator still has to do.
    """

    status: Literal[
        "pending_approval",
        "approved",
        "executing",
        "unknown",
        "completed",
        "rejected",
        "closed",
        "expired",
    ]
    approval_request_id: str
    issue: MadeT | None = None
    message: str


class ExistingCaseAnswer(BaseModel, Generic[MadeT]):
    """No proposal was made, because the source case already has an operation of its own, which
    made `MadeT` once it completed.

    A tool publishes it as a subclass of its own: a parametrized model would be advertised under a
    name that carries its parameter.
    """

    status: Literal["existing_case"]
    trace_id: str
    source: SourceCase
    approval_request_id: str | None
    state: Literal["pending_approval", "approved", "executing", "unknown", "completed", "rejected"]
    issue: MadeT | None = None
    # Set once an operator refused the case, so the caller learns why without asking.
    justification: str | None = None
    message: str
    adapter_called: Literal[False]


class RejectedResponse(BaseModel):
    """An operator refused this exact request. The refusal is final: nothing will create it."""

    status: Literal["rejected"]
    trace_id: str
    approval_request_id: str
    rejected_by: str
    justification: str
    message: str
    adapter_called: Literal[False]


# The operator's queue is read like the audit trail: a bounded page, never the whole table.
PENDING_QUEUE_DEFAULT = 50


# A proposal waiting for a decision, as the operator's queue lists one of its kind.
QueuedT = TypeVar("QueuedT", bound=BaseModel)


class ProposalQueue(BaseModel, Generic[QueuedT]):
    """One page of the proposals still open to a decision, oldest first."""

    proposals: list[QueuedT]
    # Set while more are waiting: pass it back as `after` to read the next page.
    next_after: str | None = None


class DecisionSummary(BaseModel):
    """How the decisions on proposals made in one window went.

    Counted by the window a proposal was made in; a decision or an issue counts with its
    proposal. Times are from a proposal to its decision, not from the alert behind it, which the
    gateway never sees.
    """

    since: datetime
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


class ProxyMetaResponse(BaseModel):
    """Metadata response for visible runtime context."""

    service: str
    linear_team_id: str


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
