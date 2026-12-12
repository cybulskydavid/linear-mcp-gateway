"""The routing policy, as a resource. `ProxyMCPServer.read_resource` authenticates the read and
records it."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from proxy.core.policy import POLICY_URI
from proxy.interfaces import LinearGateway


def register(mcp: MCPServer, service: LinearGateway) -> None:
    """The policy a run follows, readable as a resource.

    The handler does no I/O, so it is a coroutine: as a plain function the SDK would hand it a
    worker thread just to return text.
    """

    @mcp.resource(
        uri=POLICY_URI,
        name="ticket_routing_policy",
        description="Ticket routing policy: approval requirements and escalation rules.",
        mime_type="text/markdown",
    )
    async def ticket_routing_policy() -> str:
        """Return shared policy content; read_resource enforces access and records the read."""
        return service.policy.content
