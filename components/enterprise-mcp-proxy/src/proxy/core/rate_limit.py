"""The tool-call budget each authenticated caller gets.

The MCP specification requires servers to rate limit tool invocations. The budget is keyed by the
caller the credential proves, never by a session or a client-supplied value: `2026-07-28` has no
sessions, and anything the client names it can also rename.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime

from proxy.core.errors import RateLimited
from proxy.persistence import ProxyStore


class ToolCallLimiter:
    """A token bucket per caller: `per_minute` calls in a burst, refilled at the same rate.

    The buckets are in the shared database, so the budget is the caller's across every replica.
    Each is keyed by a caller id that comes from a verified credential, so their number is bounded
    by the people and clients the authorization server vouches for rather than by anything a
    caller can invent.
    """

    def __init__(
        self,
        store: ProxyStore,
        per_minute: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self._store = store
        self._capacity = float(per_minute)
        self._refill_per_second = per_minute / 60.0
        self.clock = clock

    def acquire(self, caller_id: str) -> None:
        """Spend one call from the caller's budget, or raise `RateLimited` with the wait."""
        wait = self._store.spend_tool_call(
            caller_id,
            capacity=self._capacity,
            per_second=self._refill_per_second,
            now=self.clock(),
        )
        if wait is not None:
            raise RateLimited(retry_after_seconds=max(1, math.ceil(wait)))
