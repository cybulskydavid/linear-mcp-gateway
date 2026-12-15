"""The gateway's own passes over approvals nothing has executed."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import anyio
from anyio.abc import TaskGroup

from proxy.background.notifications import AttentionMonitor
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind

_logger = logging.getLogger(__name__)


class ApprovalResumer:
    """Carries out waiting approvals at startup and then on a schedule, beside the notifications."""

    def __init__(
        self,
        *,
        executions: ByKind[OperationExecution[Any, Any, Any, Any]],
        limiter: anyio.CapacityLimiter,
        monitor: AttentionMonitor | None,
        interval_seconds: float,
        grace: timedelta,
    ) -> None:
        self._executions = executions
        self._limiter = limiter
        self._monitor = monitor
        self._interval_seconds = interval_seconds
        # Only approvals older than this are tried again: a younger one is still being carried
        # out by the request that approved it.
        self._grace = grace

    async def resume_approvals(
        self, approved_before: datetime | None = None, *, existing: bool = False
    ) -> None:
        """Carry out the approvals nothing has executed, kind after kind, each approval in its own
        call to a worker thread. With `existing`, only those there are when it reads the last of
        each kind: the end of the queue, whatever clock dated what was approved.

        A stop then waits for one of them at most; the rest stay approved for the next start. An
        error, on the database for instance, is logged and must never stop the gateway.
        """
        for execution in self._executions:
            await self._resume(execution, approved_before, existing)

    async def _resume(
        self,
        execution: OperationExecution[Any, Any, Any, Any],
        approved_before: datetime | None,
        existing: bool,
    ) -> None:
        """One kind's approvals, a batch at a time; an integration that cannot be called ends only
        its own kind's."""
        after: tuple[datetime, str] | None = None
        try:
            if existing:
                approved_before = await anyio.to_thread.run_sync(
                    execution.last_approval, limiter=self._limiter
                )
                if approved_before is None:
                    return
            while waiting := await anyio.to_thread.run_sync(
                partial(execution.resumable, approved_before=approved_before, after=after),
                limiter=self._limiter,
            ):
                for _, approval_request_id in waiting:
                    if not await anyio.to_thread.run_sync(
                        execution.resume, approval_request_id, limiter=self._limiter
                    ):
                        return
                after = waiting[-1]
        except Exception as exc:  # noqa: BLE001 - a failed pass must not stop the gateway
            _logger.error("Resuming approvals failed exception_type=%s", type(exc).__name__)

    async def run(self, background: TaskGroup) -> None:
        """Run until cancelled, starting the notifications in `background` as well."""
        # Told at once, whatever waits for Linear. Approvals being resumed are the exception: one of
        # them must not be reported as one nobody carried out.
        if self._monitor is not None:
            self._monitor.resuming = True
            background.start_soon(self._monitor.watch)
        await self.resume_approvals(existing=True)
        if self._monitor is not None:
            self._monitor.resuming = False
        while True:
            await anyio.sleep(self._interval_seconds)
            await self.resume_approvals(approved_before=datetime.now(UTC) - self._grace)
