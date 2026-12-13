"""MCP server with HTTP endpoints for health, metadata, and audit traces."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial

import anyio
import httpx2
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from proxy import __version__
from proxy.background.notifications import (
    AttentionMonitor,
    WebhookNotifier,
    Wording,
)
from proxy.background.resumption import ApprovalResumer
from proxy.core.decisions import Decisions, OperatorDecisions
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind
from proxy.core.policy import load_policy
from proxy.core.proposals import ProposalIntake
from proxy.core.runs import Runs
from proxy.core.service import ProxyService
from proxy.core.settlement import OperationSettlement, Settlements
from proxy.identity.auth import AgentAuthenticator
from proxy.identity.oidc import OidcClient
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.factory import build_linear_adapter
from proxy.interfaces import LinearGateway
from proxy.interfaces.bearer import BearerAuthMiddleware, build_auth_dependency
from proxy.interfaces.http_errors import handle_proxy_error, handle_validation_error
from proxy.interfaces.mcp.server import ADAPTER_CONCURRENCY, create_mcp_server
from proxy.interfaces.operator_web import register_operator_pages
from proxy.interfaces.operator_web.actions import OperatorActions
from proxy.interfaces.rest_api import register_pending_page, register_runtime_routes
from proxy.observability.access_log import redact_access_log
from proxy.observability.telemetry import configure_telemetry
from proxy.operations.create_linear_issue import CreateLinearIssue
from proxy.operations.search_linear_issues import SearchLinearIssues
from proxy.persistence import ProxyStore
from proxy.settings import ProxySettings, load_settings
from proxy.shared.errors import ProxyError

# FastAPI reads a request body before it resolves the dependencies that check the credential, so
# without a limit in front of the routes an unauthenticated caller decides how much the gateway
# buffers. The largest body the contracts allow is a creation with a 4 000-character description:
# under 30 KB even with every character escaped. The operator's decisions are smaller still.
MAX_REQUEST_BODY_BYTES = 64 * 1024
# Handshake-era clients hold a session in this process, about 40 KiB each, and opening one is not
# a tool call, so the tool-call budget does not meter it. The SDK allows 10 000, which one caller
# could fill with ~400 MiB for the half hour a session may sit idle. Past this a new session is a
# 503 and the open ones are unaffected. `2026-07-28` clients open no session at all.
MAX_LEGACY_SESSIONS = 100
# How often approvals Linear could not take are tried again, and how old one has to be.
RESUME_INTERVAL_SECONDS = 30.0
RESUME_GRACE = timedelta(seconds=30)
_MCP_MOUNT = "/mcp"


class _RestBodyLimit:
    """The body limit for the REST routes, applied before FastAPI reads a body.

    The MCP mount keeps its own guards: the bearer check refuses a missing credential before
    reading anything, and behind it the SDK applies the same limit. Wrapping the mount as well
    put a second buffering layer in front of its streams.
    """

    def __init__(self, app: ASGIApp, max_body_size: int) -> None:
        self._app = app
        self._limited = RequestBodyLimitMiddleware(app, max_body_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        mcp_request = path == _MCP_MOUNT or path.startswith(_MCP_MOUNT + "/")
        if scope["type"] == "http" and not mcp_request:
            await self._limited(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _register_resource_metadata(app: FastAPI, settings: ProxySettings) -> None:
    # RFC 9728, which the MCP authorization specification requires: where an MCP client
    # learns which authorization server issues tokens for this gateway, and for what scope.
    # Served at the path-specific location for the `/mcp` resource and at the root.
    resource_metadata = {
        "resource": settings.oauth_resource,
        "authorization_servers": [settings.oauth_issuer],
        "scopes_supported": [settings.oauth_scope],
        "bearer_methods_supported": ["header"],
    }

    async def protected_resource_metadata() -> dict[str, object]:
        return resource_metadata

    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        app.add_api_route(
            path, protected_resource_metadata, methods=["GET"], include_in_schema=False
        )


def build_service(
    settings: ProxySettings, store: ProxyStore, adapter: LinearAdapter
) -> LinearGateway:
    """The gateway's rules over `store` and `adapter`, with the kinds of operation it carries out.

    The one place that knows every kind: the core carries them out without importing any. Each
    part of the core is put together here for each kind, and the service only holds them.
    """
    creation = CreateLinearIssue(adapter=adapter, team_id=settings.linear.team_id)
    # Bound to the creation here, so a kind whose `execute` returns what its `outcome` does not
    # take is refused by the type checker.
    execution = OperationExecution(settings=settings, store=store, kind=creation)
    runs = Runs(store)
    return ProxyService(
        settings=settings,
        store=store,
        runs=runs,
        policy=load_policy(settings.policy_file),
        execution=execution,
        proposals=ProposalIntake(settings=settings, store=store, execution=execution, runs=runs),
        executions=ByKind({creation.name: execution}),
        settlement=Settlements(
            store=store,
            settlements=ByKind(
                {creation.name: OperationSettlement(settings=settings, store=store, kind=creation)}
            ),
        ),
        decisions=Decisions(
            store=store,
            decisions=ByKind(
                {
                    creation.name: OperatorDecisions(
                        settings=settings, store=store, execution=execution, queue=creation
                    )
                }
            ),
        ),
    )


def create_app(
    settings: ProxySettings | None = None,
    *,
    adapter: LinearAdapter | None = None,
    identity_transport: httpx2.BaseTransport | None = None,
    notification_transport: httpx2.BaseTransport | None = None,
) -> FastAPI:
    """Create and configure the proxy FastAPI application.

    The state database must already have the schema this version needs: `python -m proxy.admin
    migrate` brings it there, once per deployment rather than once per replica.

    `adapter` replaces the Linear adapter the settings describe, `identity_transport` the network
    to the identity provider, under both the operator sign-in and the access-token checks, and
    `notification_transport` the one to the webhook; all three for tests only.
    """

    resolved_settings = settings or load_settings()
    configure_telemetry("enterprise-mcp-proxy")
    redact_access_log()
    store = ProxyStore(
        resolved_settings.database_url.get_secret_value(),
        pool_size=resolved_settings.database_pool_size,
    )
    adapter = adapter or build_linear_adapter(resolved_settings)
    service = build_service(resolved_settings, store, adapter)
    authenticator = AgentAuthenticator(resolved_settings, transport=identity_transport)

    # Shared by every path that can wait on Linear: the search and creation tools, and the
    # operator's reconciliation, which reads the issue back.
    adapter_limiter = anyio.CapacityLimiter(ADAPTER_CONCURRENCY)
    oidc = OidcClient(resolved_settings, transport=identity_transport)
    mcp_server = create_mcp_server(
        service=service,
        settings=resolved_settings,
        search=SearchLinearIssues(adapter=adapter, store=store),
        adapter_limiter=adapter_limiter,
        authenticator=authenticator,
    )

    monitor = (
        AttentionMonitor(
            store=store,
            notifier=WebhookNotifier(
                resolved_settings.notify_webhook_url, transport=notification_transport
            ),
            wording=Wording(
                settings=resolved_settings,
                kinds=frozenset(execution.kind.name for execution in service.executions),
            ),
        )
        if resolved_settings.notify_webhook_url is not None
        else None
    )

    resumer = ApprovalResumer(
        executions=service.executions,
        limiter=adapter_limiter,
        monitor=monitor,
        interval_seconds=RESUME_INTERVAL_SECONDS,
        grace=RESUME_GRACE,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            for execution in service.executions:
                await anyio.to_thread.run_sync(execution.starting)
            # Approvals nothing has executed are carried out in the background, at once and then
            # on a schedule, so a slow Linear delays them and never the gateway's startup. A stop
            # waits for the one in flight, like any other Linear call.
            async with anyio.create_task_group() as background:
                background.start_soon(resumer.run, background)
                async with mcp_server.session_manager.run():
                    yield
                # Both loops run until told to stop; work already in a worker thread, a resumed
                # approval or one notification, still finishes first.
                background.cancel_scope.cancel()
        finally:
            if monitor is not None:
                monitor.close()
            adapter.close()
            store.close()
            oidc.close()
            authenticator.close()

    # No interactive documentation and no OpenAPI schema over HTTP: they would be the only routes
    # that describe the API to anybody who asks, and docs/operations.md describes it to people.
    app = FastAPI(
        title="Enterprise MCP Proxy",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # Registered on the base class: Starlette walks the raised exception's MRO, so one handler
    # covers every governance failure the service and the auth dependencies raise.
    app.add_exception_handler(ProxyError, partial(handle_proxy_error, authenticator.challenge))
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_middleware(_RestBodyLimit, max_body_size=MAX_REQUEST_BODY_BYTES)

    mcp_starlette_app = mcp_server.streamable_http_app(
        streamable_http_path="/",
        # The SDK's own default is 4 MiB; the mount gets the gateway's limit too, so it holds
        # wherever the mount is served from.
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        max_sessions=MAX_LEGACY_SESSIONS,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(resolved_settings.allowed_hosts),
            allowed_origins=list(resolved_settings.allowed_origins),
        ),
    )
    app.mount(_MCP_MOUNT, BearerAuthMiddleware(mcp_starlette_app, authenticator))

    _register_resource_metadata(app, resolved_settings)
    actions = OperatorActions(service, adapter_limiter)
    register_operator_pages(
        app, service=service, settings=resolved_settings, oidc=oidc, actions=actions
    )
    register_pending_page(app, resolved_settings)
    register_runtime_routes(
        app,
        service=service,
        settings=resolved_settings,
        authenticate=build_auth_dependency(authenticator),
    )
    # What the application runs on, for whoever holds the application object: a test, or an
    # embedding server's own routes.
    app.state.service = service
    app.state.actions = actions

    return app
