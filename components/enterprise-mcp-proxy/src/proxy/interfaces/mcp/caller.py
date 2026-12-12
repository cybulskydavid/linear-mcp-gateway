"""Who is calling over MCP, and the run a read names."""

from __future__ import annotations

from dataclasses import replace

from mcp.server.mcpserver.context import Context

from proxy.identity.auth import AgentAuthenticator
from proxy.identity.errors import AuthenticationError
from proxy.identity.persons import CallerIdentity
from proxy.interfaces.bearer import verified_caller

# Run correlation travels in the request `_meta`, not in HTTP headers: `_meta` exists on every
# transport, so the same keys correlate a read over stdio or HTTP. Keys use this project's own
# reverse-DNS prefix, because `io.modelcontextprotocol/*` is reserved by the specification.
RUN_ID_META_KEY = "io.github.cybulskydavid/run-id"


def meta_value(context: Context | None, key: str) -> str | None:
    """Read one correlation value from the request `_meta`.

    The value is client-supplied: it correlates a read with a run and is validated like any
    other input. It is never evidence of identity.
    """
    meta = context.request_context.meta if context else None
    value = (meta or {}).get(key)
    return value if isinstance(value, str) else None


def resolve_caller(ctx: Context | None, authenticator: AgentAuthenticator) -> CallerIdentity:
    """The caller this request's credential proves.

    Every 2026-07-28 request declares its own protocol version, so the version is taken from
    this request and recorded with the caller for the audit trail.
    """
    if ctx is None:
        raise AuthenticationError("missing authorization header", credential_presented=False)
    caller = verified_caller(ctx.request_context.request, authenticator)
    return replace(caller, protocol_version=ctx.protocol_version)
