"""`create_linear_issue`: the only tool with a side effect, and the pause that stands in front of
it."""

from __future__ import annotations

from functools import partial

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import InputRequiredResult, ToolAnnotations

from proxy.core.errors import ApprovalPending, OperationConflict
from proxy.core.kinds import ApprovalPayload, SourceCase
from proxy.core.proposals import (
    ApprovedResponse,
    ExistingCaseAnswer,
    InputRequiredResponse,
    ProposalAnswer,
    ReadyToExecute,
    RejectedResponse,
)
from proxy.core.runs import RunId
from proxy.identity.auth import AgentAuthenticator
from proxy.integrations.linear.models import LinearIssue
from proxy.interfaces import LinearGateway
from proxy.interfaces.mcp.caller import resolve_caller
from proxy.interfaces.mcp.errors import operation_errors
from proxy.interfaces.mcp.pause import (
    PENDING_AFTER_DELIVERY,
    approval_from_input_responses,
    delivers_url_elicitation,
    operator_approval_required,
)
from proxy.operations.create_linear_issue.models import (
    CreateLinearIssueRequest,
    CreateLinearIssueSuccess,
    ExistingSourceCaseResponse,
    IssueDescription,
    IssuePriority,
    IssueTitle,
)
from proxy.settings import ProxySettings

# The name clients call the creation tool by. Its operations are stored, and its events named,
# under its kind's name, which does not follow this one: renaming the tool keeps them.
CREATE_LINEAR_ISSUE = "create_linear_issue"


# What the creation tool returns, under the names it publishes, in the order of its schema's
# variants.
PublishedCreation = (
    InputRequiredResponse
    | ApprovedResponse
    | CreateLinearIssueSuccess
    | ExistingSourceCaseResponse
    | RejectedResponse
)


def _published(
    result: ProposalAnswer[CreateLinearIssueSuccess, LinearIssue],
) -> PublishedCreation:
    """The core's answer under the names the tool publishes: an existing case as
    `ExistingSourceCaseResponse`, which a client knows the schema of."""
    if isinstance(result, ExistingCaseAnswer):
        return ExistingSourceCaseResponse.model_validate(result, from_attributes=True)
    return result


def register(
    mcp: MCPServer,
    service: LinearGateway,
    settings: ProxySettings,
    authenticator: AgentAuthenticator,
    adapter_limiter: anyio.CapacityLimiter,
) -> None:
    """The only tool with a side effect, and the pause that stands in front of it."""

    @mcp.tool(
        name=CREATE_LINEAR_ISSUE,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            # Replay needs key reuse and a completed operation; native retries repeat arguments.
            idempotent_hint=False,
        ),
        description=(
            "Every issue creation requires an independent operator decision that this client "
            "cannot supply. The first call pauses before any side effect: clients that support "
            "URL-mode elicitation receive an input_required result with a link to operator "
            "instructions; every other client receives status input_required with "
            "approval_request_id. When the operator approves, the gateway creates the issue "
            "itself; retry the exact same arguments (clients without URL-mode elicitation also "
            "pass approval_request_id) to get the outcome. Status approved means the decision is "
            "made and the gateway still has to carry it out. The server recognises the operation, "
            "so a changed argument is a different proposal and needs its own decision. If the "
            "operator rejects it, the retry returns status rejected with the operator's reason, "
            "and that request never executes. "
            "Executing or unknown outcomes require operator reconciliation, "
            "never a replacement creation. source names the incident in the system that "
            "reported it: while an operation for that source case is open or done, another "
            "proposal for it returns status existing_case, pointing at that operation, instead "
            "of a new proposal. A rejection closes the source case. run_id is the one "
            "read_policy returned."
        ),
    )
    async def create_linear_issue(  # noqa: PLR0913, PLR0917 - the tool's arguments are its schema
        run_id: RunId,
        title: IssueTitle,
        description: IssueDescription,
        priority: IssuePriority,
        source: SourceCase,
        ctx: Context,
        approval: ApprovalPayload | None = None,
    ) -> PublishedCreation | InputRequiredResult:
        native = delivers_url_elicitation(ctx)
        # What an earlier round paused on, when this call is the native retry of it.
        paused_on = ctx.request_state if native and approval is None else None
        with operation_errors(ToolError):
            caller = resolve_caller(ctx, authenticator)
            if paused_on is not None:
                approval = approval_from_input_responses(ctx, paused_on)
            request = CreateLinearIssueRequest(
                run_id=run_id,
                title=title,
                description=description,
                priority=priority,
                source=source,
                approval=approval,
            )
            try:
                # The service is synchronous, so it runs on worker threads: what only needs the
                # database on the shared pool, and the call to Linear under the adapter limiter.
                # Proposing never waits for a place among the calls to Linear. A cancelled request
                # waits for its thread: a claimed creation is never abandoned halfway, and a client
                # that re-issues the call gets the stored result.
                result = await anyio.to_thread.run_sync(
                    partial(service.proposals.answer_or_prepare, request=request, caller=caller)
                )
                if isinstance(result, ReadyToExecute):
                    result = await anyio.to_thread.run_sync(
                        service.proposals.execute, result, limiter=adapter_limiter
                    )
            except ApprovalPending:
                if paused_on is not None:
                    raise OperationConflict(PENDING_AFTER_DELIVERY) from None
                raise
            if native and isinstance(result, InputRequiredResponse):
                return operator_approval_required(result, settings)
            return _published(result)
