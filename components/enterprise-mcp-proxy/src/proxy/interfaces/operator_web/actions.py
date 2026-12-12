"""What an operator can do, each part of it on the threads it may hold up.

Calls that can wait on Linear share a small number of places. A decision must not queue for one:
with all of them taken by slow searches, an approval given in time would be recorded too late, and
refused. So a decision is recorded first, a short write on the shared pool, and only carrying it
out waits for a place.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any, Generic

import anyio

from proxy.core.decisions import ApprovalOutcome
from proxy.core.kinds import MadeT, Routed
from proxy.core.service import ProxyService
from proxy.core.settlement import ReconciliationOutcome
from proxy.operations.create_linear_issue.models import PendingProposal


class OperatorActions(Generic[MadeT]):
    """What the operator's pages do, kept apart from how a page asks for it.

    Each returns what it led to with the name of the operation's kind, as the core routed it, so a
    page shows it as that kind's pages do without reading the operation once it is recorded.
    """

    def __init__(
        self,
        service: ProxyService[Any, MadeT, Any, PendingProposal],
        adapter_limiter: anyio.CapacityLimiter,
    ) -> None:
        self._decisions = service.decisions
        self._settlement = service.settlement
        self._adapter_limiter = adapter_limiter

    async def approve(
        self, approval_request_id: str, **decision: Any
    ) -> Routed[ApprovalOutcome[MadeT]]:
        await self._record(
            self._decisions.approve, approval_request_id=approval_request_id, **decision
        )
        return await self._call_linear(self._decisions.carry_out_routed, approval_request_id)

    async def reject(
        self, approval_request_id: str, **decision: Any
    ) -> Routed[ApprovalOutcome[MadeT]]:
        await self._record(
            self._decisions.reject, approval_request_id=approval_request_id, **decision
        )
        return await self._status(approval_request_id)

    async def close(
        self, approval_request_id: str, **decision: Any
    ) -> Routed[ApprovalOutcome[MadeT]]:
        """Looks for the issue in Linear first, so it waits for a place too."""
        await self._call_linear(
            self._settlement.close, approval_request_id=approval_request_id, **decision
        )
        return await self._status(approval_request_id)

    async def reconcile(
        self, approval_request_id: str, **decision: Any
    ) -> Routed[ReconciliationOutcome]:
        """Reads the issue back from Linear, so it waits for a place like everything that does."""
        return await self._call_linear(
            self._settlement.reconcile_routed, approval_request_id=approval_request_id, **decision
        )

    async def _status(self, approval_request_id: str) -> Routed[ApprovalOutcome[MadeT]]:
        return await self._record(self._decisions.approval_status_routed, approval_request_id)

    async def _record(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run what only needs the gateway's state, on the shared pool."""
        return await anyio.to_thread.run_sync(partial(call, *args, **kwargs))

    async def _call_linear(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run what can wait on Linear, once there is a place among those calls."""
        return await anyio.to_thread.run_sync(
            partial(call, *args, **kwargs), limiter=self._adapter_limiter
        )
