"""Searching Linear's issues for an agent's run: read-only, and recorded under the run."""

from __future__ import annotations

from proxy.core.audit import record_event, trace_id
from proxy.core.runs import Runs
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.models import LinearIssue
from proxy.operations.search_linear_issues.models import (
    SearchLinearIssuesRequest,
    SearchLinearIssuesResponse,
)
from proxy.persistence import ProxyStore


class SearchLinearIssues:
    """A search of the issues Linear's client can see, which changes nothing in Linear."""

    def __init__(self, *, adapter: LinearAdapter, store: ProxyStore) -> None:
        self._adapter = adapter
        self._store = store
        self._runs = Runs(store)

    def search_linear_issues(
        self,
        *,
        request: SearchLinearIssuesRequest,
        caller: CallerIdentity,
    ) -> SearchLinearIssuesResponse:
        """A read-only search of Linear, filed under the run."""
        self._runs.require(request.run_id, caller)
        adapter_issues = self._adapter.search_issues(query=request.query, limit=request.limit)
        issues = [
            LinearIssue.model_validate(issue, from_attributes=True) for issue in adapter_issues
        ]

        with self._store.transaction() as transaction:
            record_event(
                transaction,
                "tool.search_linear_issues",
                run_id=request.run_id,
                caller_id=caller.user_id,
                details={"query": request.query, "count": str(len(issues))},
                protocol_version=caller.protocol_version,
            )

        return SearchLinearIssuesResponse(trace_id=trace_id(request.run_id), issues=issues)
