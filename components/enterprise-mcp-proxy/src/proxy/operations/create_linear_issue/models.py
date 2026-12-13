"""What an agent asks of a creation, what it gets, and how the operators' queue lists one."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from proxy.core.decisions import ProposalQueue
from proxy.core.kinds import ApprovalPayload, SourceCase
from proxy.core.proposals import ExistingCaseAnswer
from proxy.core.runs import RunId
from proxy.integrations.linear.models import LinearIssue, ReportedPriority
from proxy.shared.validation import READABLE, READABLE_TEXT, SINGLE_LINE

IssueTitle = Annotated[
    str,
    Field(min_length=5, max_length=140, pattern=r"\S", description=f"One line. {READABLE_TEXT}"),
    READABLE,
    SINGLE_LINE,
]
IssueDescription = Annotated[
    str, Field(min_length=5, max_length=4000, pattern=r"\S", description=READABLE_TEXT), READABLE
]

# What an agent chooses from. Names say what they mean; Linear's numbers, where 1 is the most
# urgent, are easy to read backwards.
IssuePriority = Annotated[
    Literal["urgent", "high", "medium", "low"],
    Field(description="How soon the issue needs attention: urgent, high, medium or low."),
]


class CreateLinearIssueRequest(BaseModel):
    """Request payload for governed issue creation."""

    run_id: RunId
    title: IssueTitle
    description: IssueDescription
    priority: IssuePriority
    source: SourceCase
    approval: ApprovalPayload | None = None


class CreateLinearIssueSuccess(BaseModel):
    """Successful mutation response."""

    status: Literal["ok"]
    trace_id: str
    adapter: str
    issue: LinearIssue
    idempotent_replay: bool = False


class ExistingSourceCaseResponse(ExistingCaseAnswer[LinearIssue]):
    """No proposal was made, because the source case already has an operation of its own.

    Points at that operation instead: its approval reference, where it stands, and the issue once
    one exists. This run stops.
    """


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


# The queue of proposals to create an issue.
PendingProposalsResponse = ProposalQueue[PendingProposal]
