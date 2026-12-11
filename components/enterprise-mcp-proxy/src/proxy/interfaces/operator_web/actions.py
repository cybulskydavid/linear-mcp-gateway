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

from proxy.core.service import ProxyService
from proxy.models import ApprovalOutcome, MadeT, ReconciliationOutcome
from proxy.persistence import StoredOperation


class OperatorActions(Generic[MadeT]):
    """What the operator's pages do, kept apart from how a page asks for it."""

    def __init__(
        self, service: ProxyService[MadeT], adapter_limiter: anyio.CapacityLimiter
    ) -> None:
        self._decisions = service.decisions
        self._settlement = service.settlement
        self._adapter_limiter = adapter_limiter

    async def approve(self, approval_request_id: str, **decision: Any) -> ApprovalOutcome[MadeT]:
        await self._record(
            self._decisions.approve, approval_request_id=approval_request_id, **decision
        )
        return await self._call_linear(self._decisions.carry_out, approval_request_id)

    async def reject(self, approval_request_id: str, **decision: Any) -> ApprovalOutcome[MadeT]:
        await self._record(
            self._decisions.reject, approval_request_id=approval_request_id, **decision
        )
        return await self._status(approval_request_id)

    async def close(self, approval_request_id: str, **decision: Any) -> ApprovalOutcome[MadeT]:
        """Looks for the issue in Linear first, so it waits for a place too."""
        await self._call_linear(
            self._settlement.close, approval_request_id=approval_request_id, **decision
        )
        return await self._status(approval_request_id)

    async def reconcile(self, approval_request_id: str, **decision: Any) -> ReconciliationOutcome:
        """Reads the issue back from Linear, so it waits for a place like everything that does."""
        return await self._call_linear(
            self._settlement.reconcile, approval_request_id=approval_request_id, **decision
        )

    async def stored(self, approval_request_id: str) -> StoredOperation:
        """The operation as it is stored, also one set aside since."""
        return await self._record(self._decisions.inspect_approval, approval_request_id)

    async def _status(self, approval_request_id: str) -> ApprovalOutcome[MadeT]:
        return await self._record(self._decisions.approval_status, approval_request_id)

    async def _record(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run what only needs the gateway's state, on the shared pool."""
        return await anyio.to_thread.run_sync(partial(call, *args, **kwargs))

    async def _call_linear(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run what can wait on Linear, once there is a place among those calls."""
        return await anyio.to_thread.run_sync(
            partial(call, *args, **kwargs), limiter=self._adapter_limiter
        )
