"""Pydantic models for proxy contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Generic, Literal, TypeGuard, TypeVar

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field


def _storable(text: str) -> str:
    """Refuse text PostgreSQL cannot hold: a NUL character, which neither `text` nor `jsonb` takes.

    Refused here, the caller is told what is wrong with it; written, it would fail the statement.
    """
    if "\x00" in text:
        raise ValueError("must not contain a NUL character")
    return text


# Characters Python counts as printable that show nothing: the Hangul fillers and the blank
# Braille pattern. Unicode may hold others.
_BLANK_THOUGH_PRINTABLE = frozenset("\u115f\u1160\u2800\u3164\uffa0")
# The embeddings, overrides and isolates, which can show text in another order than it is stored
# and sent in. The marks right-to-left text is written with, such as U+200F, are not among them.
_REORDERING = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _with_something_to_read(text: str) -> str:
    """Refuse text a person would see as empty, spaces and characters that show nothing, text they
    could read in another order than it is written, and text that cannot be stored."""
    if not any(
        character.isprintable()
        and not character.isspace()
        and character not in _BLANK_THOUGH_PRINTABLE
        for character in text
    ):
        raise ValueError("must contain at least one visible character")
    if not _REORDERING.isdisjoint(text):
        raise ValueError("must not contain characters that change the direction of text")
    return _storable(text)


def _on_one_line(text: str) -> str:
    """Refuse a line break of any kind, a trailing one included."""
    if text.splitlines() != [text]:
        raise ValueError("must be a single line")
    return text


_STORABLE = AfterValidator(_storable)
_READABLE = AfterValidator(_with_something_to_read)
_SINGLE_LINE = AfterValidator(_on_one_line)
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
SearchQuery = Annotated[str, Field(min_length=1, max_length=300, pattern=r"\S"), _READABLE]
SearchLimit = Annotated[int, Field(ge=1, le=20)]
IssueTitle = Annotated[
    str, Field(min_length=5, max_length=140, pattern=r"\S"), _READABLE, _SINGLE_LINE
]
IssueDescription = Annotated[str, Field(min_length=5, max_length=4000, pattern=r"\S"), _READABLE]
Justification = Annotated[str, Field(min_length=3, max_length=500, pattern=r"\S"), _READABLE]
# An id a caller or an operator hands back, to name an approval or an issue.
ReferenceId = Annotated[str, Field(min_length=1, max_length=128), _STORABLE]
# Linear's priority scale: 0 is no priority, then 1, urgent, to 4, low. An operation is stored,
# hashed and sent on it, so an operation proposed before priorities had names keeps its key.
LINEAR_PRIORITY = {"none": 0, "urgent": 1, "high": 2, "medium": 3, "low": 4}
_PRIORITY_NAMES = {level: name for name, level in LINEAR_PRIORITY.items()}


def _is_number(value: object) -> TypeGuard[int]:
    """Whether a value is an integer that is not a boolean, which Python counts as one."""
    return isinstance(value, int) and not isinstance(value, bool)


def priority_name(level: object) -> str:
    """A priority on Linear's scale, by its name; anything else as it is."""
    if _is_number(level) and level in _PRIORITY_NAMES:
        return _PRIORITY_NAMES[level]
    return str(level)


def _by_name(value: object) -> object:
    """A priority Linear reports, or that a stored request holds, as the name an agent reads."""
    return priority_name(value) if _is_number(value) else value


# What an agent chooses from. Names say what they mean; Linear's numbers, where 1 is the most
# urgent, are easy to read backwards.
IssuePriority = Annotated[
    Literal["urgent", "high", "medium", "low"],
    Field(description="How soon the issue needs attention: urgent, high, medium or low."),
]
# A priority as Linear reports it, by name. An issue somebody else created may have none.
ReportedPriority = Annotated[
    Literal["none", "urgent", "high", "medium", "low"], BeforeValidator(_by_name)
]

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


class SearchLinearIssuesRequest(BaseModel):
    """Request payload for read-only issue search."""

    run_id: RunId
    query: SearchQuery
    limit: SearchLimit = 5


class LinearIssue(BaseModel):
    """Linear issue summary returned by adapters."""

    issue_id: str
    title: str
    priority: ReportedPriority
    url: str | None = None


class SearchLinearIssuesResponse(BaseModel):
    """Response payload for read-only issue search."""

    trace_id: str
    issues: list[LinearIssue]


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


class CreateLinearIssueRequest(BaseModel):
    """Request payload for governed issue creation."""

    run_id: RunId
    title: IssueTitle
    description: IssueDescription
    priority: IssuePriority
    source: SourceCase
    approval: ApprovalPayload | None = None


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


class CreateLinearIssueSuccess(BaseModel):
    """Successful mutation response."""

    status: Literal["ok"]
    trace_id: str
    adapter: str
    issue: LinearIssue
    idempotent_replay: bool = False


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


class ExistingSourceCaseResponse(ExistingCaseAnswer[LinearIssue]):
    """No proposal was made, because the source case already has an operation of its own.

    Points at that operation instead: its approval reference, where it stands, and the issue once
    one exists. This run stops.
    """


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


class PendingProposal(BaseModel):
    """One proposal waiting for an operator, as the queue lists it: enough to pick it, not to
    decide it. The decision is made on the full stored proposal."""

    approval_request_id: str
    caller_id: str
    run_id: str
    title: str
    priority: ReportedPriority
    source: SourceCase | None = None
    created_at: datetime
    expires_at: datetime


# A proposal waiting for a decision, as the operator's queue lists one of its kind.
QueuedT = TypeVar("QueuedT", bound=BaseModel)


class ProposalQueue(BaseModel, Generic[QueuedT]):
    """One page of the proposals still open to a decision, oldest first."""

    proposals: list[QueuedT]
    # Set while more are waiting: pass it back as `after` to read the next page.
    next_after: str | None = None


# The queue of proposals to create an issue.
PendingProposalsResponse = ProposalQueue[PendingProposal]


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
