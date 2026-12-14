"""The MCP server: it authenticates and audits resource reads, meters and redacts tool calls, and
puts the tools, resources and prompts together."""

from __future__ import annotations

from functools import partial
from typing import Any

import anyio.to_thread
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ResourceError, ToolError, UnexpectedToolError
from mcp.server.request_state import RequestStateSecurity
from pydantic import AnyUrl, ValidationError

from proxy import __version__
from proxy.core.policy import POLICY_URI, ReadPolicyRequest
from proxy.core.rate_limit import ToolCallLimiter
from proxy.identity.auth import AgentAuthenticator
from proxy.interfaces import LinearGateway
from proxy.interfaces.mcp.caller import RUN_ID_META_KEY, meta_value, resolve_caller
from proxy.interfaces.mcp.errors import operation_errors, unexpected_error
from proxy.interfaces.mcp.prompts import incident_escalation
from proxy.interfaces.mcp.resources import policy
from proxy.interfaces.mcp.tools import create_linear_issue, read_policy, search_linear_issues
from proxy.operations.search_linear_issues import SearchLinearIssues
from proxy.settings import ProxySettings

# The catalog and the policy do not change while the process runs, and a change to either is a
# deployment. Unset, these results carry `ttlMs: 0` — immediately stale — so every client re-reads
# a fixed list on every connection, which is the context cost `2026-07-28` added these fields to
# remove. `private` because everything here sits behind a credential: a shared intermediary must
# not serve one caller's catalog to another.
_CATALOG_TTL_MS = 300_000
_CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "server/discover": CacheHint(ttl_ms=_CATALOG_TTL_MS, scope="private"),
    "tools/list": CacheHint(ttl_ms=_CATALOG_TTL_MS, scope="private"),
    "prompts/list": CacheHint(ttl_ms=_CATALOG_TTL_MS, scope="private"),
    "resources/list": CacheHint(ttl_ms=_CATALOG_TTL_MS, scope="private"),
    "resources/templates/list": CacheHint(ttl_ms=_CATALOG_TTL_MS, scope="private"),
    # Not the policy read: it is audited, and a cached read is an audit event that never happened.
    "resources/read": CacheHint(ttl_ms=0, scope="private"),
}


def request_state_security(settings: ProxySettings) -> RequestStateSecurity:
    """How the `requestState` of a native approval pause is sealed, and for how long it opens.

    The SDK's default key is made when the process starts and dies with it, so a client resuming on
    another replica, or after a restart, would be refused while its proposal still waited in the
    database. The key is the deployment's instead, the same on every replica. The state lasts as
    long as the proposal it names, and is this gateway's alone: another service sharing the key
    cannot hand its state here.
    """
    return RequestStateSecurity(
        keys=[settings.request_state_secret.get_secret_value()],
        ttl=settings.approval_ttl_seconds,
        audience=settings.oauth_resource,
    )


class ProxyMCPServer(MCPServer):
    """MCP server that authenticates and audits resource reads, meters and redacts tool calls.

    The SDK does not inject context into static resource handlers, so resource reads are
    authenticated and audited here. Every tool call and resource read spends the caller's budget
    before any handler runs, and tool errors are redacted before reaching clients or logs.
    """

    def __init__(
        self,
        service: LinearGateway,
        settings: ProxySettings,
        authenticator: AgentAuthenticator,
    ) -> None:
        super().__init__(
            name="enterprise-mcp-proxy",
            version=__version__,
            cache_hints=_CACHE_HINTS,
            request_state_security=request_state_security(settings),
        )
        self._service = service
        self._authenticator = authenticator
        self._tool_calls = ToolCallLimiter(service.store, settings.tool_calls_per_minute)

    async def read_resource(self, uri: AnyUrl | str, context: Context | None = None) -> Any:
        request: ReadPolicyRequest | None = None
        with operation_errors(ResourceError):
            caller = resolve_caller(context, self._authenticator)
            # Spent as a tool call spends it, and before the read: reading the policy takes the
            # write lock, adds to the audit trail, and may start a run.
            await anyio.to_thread.run_sync(self._tool_calls.acquire, caller.user_id)
            if str(uri) == POLICY_URI:
                # A host that names no run has the read filed under a run of its own.
                request = ReadPolicyRequest(run_id=meta_value(context, RUN_ID_META_KEY))

        result = await super().read_resource(uri, context)

        # Audit after the read resolves: a rejected URI must not leave a policy.read
        # event claiming a read that never returned content.
        if request is not None:
            with operation_errors(ResourceError):
                await anyio.to_thread.run_sync(
                    partial(self._service.read_policy, run_id=request.run_id, caller=caller)
                )
        return result

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context | None = None,
    ) -> Any:
        # Metered before the handler, so a refused call does no work: no validation, no audit
        # event. Authentication comes first, because the budget belongs to the caller the
        # credential proves; an unknown tool name still spends it.
        with operation_errors(ToolError):
            caller = resolve_caller(context, self._authenticator)
            await anyio.to_thread.run_sync(self._tool_calls.acquire, caller.user_id)
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            raise ToolError(unexpected_error(exc)) from None
        except ToolError as exc:
            if isinstance(exc.__cause__, ValidationError):
                raise ToolError("Invalid arguments. Check the advertised tool schema.") from None
            raise


# A Linear call holds its worker thread for as long as Linear takes to answer. Those calls get a
# limiter of their own, so a slow Linear can exhaust only these threads and never anyio's shared
# pool, which also serves the operator's endpoints and every audit write.
ADAPTER_CONCURRENCY = 8


def create_mcp_server(
    service: LinearGateway,
    settings: ProxySettings,
    search: SearchLinearIssues,
    adapter_limiter: anyio.CapacityLimiter | None = None,
    authenticator: AgentAuthenticator | None = None,
) -> MCPServer:
    """Build an MCPServer that wraps the governed ProxyService, and `search`, the read-only search
    `proxy.server` chose.

    Each tool, resource and prompt registers itself from its own module, in the order the catalog
    lists them. `adapter_limiter` bounds the calls that can reach Linear; the application passes
    the one its REST routes share.
    """
    limiter = adapter_limiter or anyio.CapacityLimiter(ADAPTER_CONCURRENCY)
    authenticator = authenticator or AgentAuthenticator(settings)
    mcp = ProxyMCPServer(service, settings, authenticator)
    policy.register(mcp, service)
    incident_escalation.register(mcp, authenticator)
    read_policy.register(mcp, service, authenticator)
    search_linear_issues.register(mcp, search, authenticator, limiter)
    create_linear_issue.register(mcp, service, settings, authenticator, limiter)
    return mcp
