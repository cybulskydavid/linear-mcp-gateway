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

_logger = logging.getLogger(__name__)


class ApprovalResumer:
    """Carries out waiting approvals at startup and then on a schedule, beside the notifications."""

    def __init__(
        self,
        *,
        execution: OperationExecution[Any, Any, Any, Any],
        limiter: anyio.CapacityLimiter,
        monitor: AttentionMonitor | None,
        interval_seconds: float,
        grace: timedelta,
    ) -> None:
        self._execution = execution
        self._limiter = limiter
        self._monitor = monitor
        self._interval_seconds = interval_seconds
        # Only approvals older than this are tried again: a younger one is still being carried
        # out by the request that approved it.
        self._grace = grace

    async def resume_approvals(self, approved_before: datetime | None = None) -> None:
        """Carry out the approvals nothing has executed, each in its own call to a worker thread.

        A stop then waits for one of them at most; the rest stay approved for the next start. An
        error, on the database for instance, is logged and must never stop the gateway.
        """
        try:
            waiting = await anyio.to_thread.run_sync(
                partial(self._execution.resumable, approved_before=approved_before),
                limiter=self._limiter,
            )
            for approval_request_id in waiting:
                if not await anyio.to_thread.run_sync(
                    self._execution.resume, approval_request_id, limiter=self._limiter
                ):
                    break
        except Exception as exc:  # noqa: BLE001 - a failed pass must not stop the gateway
            _logger.error("Resuming approvals failed exception_type=%s", type(exc).__name__)

    async def run(self, background: TaskGroup) -> None:
        """Run until cancelled, starting the notifications in `background` as well."""
        # Told at once, whatever waits for Linear. Approvals being resumed are the exception: one of
        # them must not be reported as one nobody carried out.
        if self._monitor is not None:
            self._monitor.resuming = True
            background.start_soon(self._monitor.watch)
        await self.resume_approvals()
        if self._monitor is not None:
            self._monitor.resuming = False
        while True:
            await anyio.sleep(self._interval_seconds)
            await self.resume_approvals(approved_before=datetime.now(UTC) - self._grace)
