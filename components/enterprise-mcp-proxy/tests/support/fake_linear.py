"""A deterministic stand-in for Linear, for tests only: the gateway itself only ever talks to
Linear."""

from __future__ import annotations

import hashlib

from proxy.adapters.base import LinearAdapter
from proxy.adapters.models import AdapterIssue


class MockLinearAdapter(LinearAdapter):
    """Deterministic adapter over a fixed backlog, holding no state of its own."""

    name = "MOCK"

    # A fixed backlog of near neighbours rather than exact matches: one neighbouring symptom, one
    # unrelated item, one piece of housekeeping. Nothing here repeats the caller's query. A search
    # result that quotes the query back reads as an exact match to anything that reasons over it,
    # and a reader asked to judge whether work is already covered will answer yes every time.
    _BACKLOG = (
        AdapterIssue(
            issue_id="MOCK-074",
            title="Checkout p99 latency regression after the connection pool change",
            priority=3,
        ),
        AdapterIssue(
            issue_id="MOCK-101",
            title="Refund webhook retries exhausted for two merchants",
            priority=2,
        ),
        AdapterIssue(
            issue_id="MOCK-066",
            title="Escalation workflow verification",
            priority=3,
        ),
    )

    def search_issues(self, *, query: str, limit: int) -> list[AdapterIssue]:  # noqa: ARG002 - same signature as the adapter
        return list(self._BACKLOG[:limit])

    def create_issue(
        self,
        *,
        title: str,
        description: str,  # noqa: ARG002 - part of the LinearAdapter contract; the mock ignores it
        priority: int,
        issue_id: str,  # noqa: ARG002 - part of the LinearAdapter contract; the mock ignores it
        idempotency_key: str,
    ) -> AdapterIssue:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:6].upper()
        return AdapterIssue(issue_id=f"MOCK-{digest}", title=title, priority=priority)
