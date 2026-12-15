"""The REST routes: the elicitation landing page, and what a running gateway tells about itself."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from proxy.core.audit import (
    AUDIT_TRAIL_CURSOR_MAX,
    AUDIT_TRAIL_PAGE_DEFAULT,
    AUDIT_TRAIL_PAGE_MAX,
    TraceResponse,
)
from proxy.identity.persons import CallerIdentity
from proxy.interfaces import LinearGateway
from proxy.settings import ProxySettings


class ProxyMetaResponse(BaseModel):
    """Metadata response for visible runtime context."""

    service: str
    linear_team_id: str


def register_pending_page(app: FastAPI, settings: ProxySettings) -> None:
    @app.get("/approvals/{approval_request_id}/pending", response_class=PlainTextResponse)
    async def pending_approval(approval_request_id: UUID) -> str:
        """Landing page for the URL-mode elicitation sent to MCP clients.

        Deliberately unauthenticated, read-only, and uninformative: the same text for any
        well-formed id, whether it exists or not, and no request details. It tells a human
        where the decision is made; it cannot make one. Plain text avoids reflecting input
        into HTML.
        """
        return "\n".join(
            [
                f"Approval {approval_request_id} needs an independent operator decision.",
                "",
                "This page cannot approve anything, and neither can the client that opened it.",
                "An operator signs in with their organization account and decides at:",
                "",
                f"    {settings.public_base_url}/operator/proposals/{approval_request_id}",
                "",
            ]
        )


def register_runtime_routes(
    app: FastAPI,
    *,
    service: LinearGateway,
    settings: ProxySettings,
    authenticate: Callable[..., Any],
) -> None:
    """Health, metadata, and a run's audit trail."""

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/meta", response_model=ProxyMetaResponse)
    async def meta(_: CallerIdentity = Depends(authenticate)) -> ProxyMetaResponse:
        return ProxyMetaResponse(
            service="enterprise-mcp-proxy", linear_team_id=settings.linear.team_id
        )

    @app.get("/trace/{run_id}", response_model=TraceResponse)
    def trace(
        run_id: str,
        caller: CallerIdentity = Depends(authenticate),
        after: Annotated[int | None, Query(ge=0, le=AUDIT_TRAIL_CURSOR_MAX)] = None,
        limit: Annotated[int, Query(ge=1, le=AUDIT_TRAIL_PAGE_MAX)] = AUDIT_TRAIL_PAGE_DEFAULT,
    ) -> TraceResponse:
        """One page of the events of the run that this caller caused.

        For the people and tools behind the agent's credential, not for the model: no MCP tool
        returns the trail.
        """
        return service.get_trace(run_id=run_id, caller=caller, after=after, limit=limit)
