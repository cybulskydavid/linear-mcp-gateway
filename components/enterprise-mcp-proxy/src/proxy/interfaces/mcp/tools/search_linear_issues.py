"""`search_linear_issues`: a read-only search of Linear, filed under the run."""

from __future__ import annotations

from functools import partial

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from proxy.core.runs import RunId
from proxy.identity.auth import AgentAuthenticator
from proxy.interfaces.mcp.caller import resolve_caller
from proxy.interfaces.mcp.errors import operation_errors
from proxy.operations.search_linear_issues import SearchLinearIssues
from proxy.operations.search_linear_issues.models import (
    SearchLimit,
    SearchLinearIssuesRequest,
    SearchLinearIssuesResponse,
    SearchQuery,
)


def register(
    mcp: MCPServer,
    search: SearchLinearIssues,
    authenticator: AgentAuthenticator,
    adapter_limiter: anyio.CapacityLimiter,
) -> None:
    """A tool that answers a question and needs no decision. The search can wait on Linear, so it
    runs under the adapter limiter."""

    @mcp.tool(
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
        description=(
            "Read-only search of Linear issues. Returns matching issue IDs and titles. "
            "Does not create or modify any data. run_id is the one read_policy returned."
        ),
    )
    async def search_linear_issues(
        run_id: RunId,
        query: SearchQuery,
        ctx: Context,
        limit: SearchLimit = 5,
    ) -> SearchLinearIssuesResponse:
        with operation_errors(ToolError):
            caller = resolve_caller(ctx, authenticator)
            request = SearchLinearIssuesRequest(run_id=run_id, query=query, limit=limit)
            return await anyio.to_thread.run_sync(
                partial(search.search_linear_issues, request=request, caller=caller),
                limiter=adapter_limiter,
            )
