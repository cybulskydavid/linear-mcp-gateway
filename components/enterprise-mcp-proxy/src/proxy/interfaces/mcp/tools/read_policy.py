"""`read_policy`: the policy in force, read within a run or starting one."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from proxy.core.policy import PolicyResourceResponse
from proxy.core.runs import RunId
from proxy.identity.auth import AgentAuthenticator
from proxy.interfaces import LinearGateway
from proxy.interfaces.mcp.caller import resolve_caller
from proxy.interfaces.mcp.errors import operation_errors


def register(mcp: MCPServer, service: LinearGateway, authenticator: AgentAuthenticator) -> None:
    """A tool that answers a question and needs no decision. The read touches only the database,
    so it stays a plain function on the shared pool."""

    @mcp.tool(
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
        description=(
            "Read the ticket routing policy. Called without run_id, it starts a run for this "
            "escalation and returns its run_id: pass that run_id to every later tool call. "
            "Called with a run_id, it reads the policy again within that run. Either way the read "
            "is recorded in the run's audit trail."
        ),
    )
    def read_policy(ctx: Context, run_id: RunId | None = None) -> PolicyResourceResponse:
        with operation_errors(ToolError):
            caller = resolve_caller(ctx, authenticator)
            return service.read_policy(run_id=run_id, caller=caller)
