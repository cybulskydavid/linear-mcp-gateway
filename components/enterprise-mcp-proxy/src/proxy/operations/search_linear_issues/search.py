"""Searching Linear's issues for an agent's run: read-only, and recorded under the run.

Linear's refusals hold a search as they hold an operation, and the hold is shared: a search does
not ask Linear while a rate limit or a refused credential holds it, and a refusal a search meets
holds every call to Linear, operations' too.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from proxy.core.audit import record_event, trace_id
from proxy.core.integration_errors import CREDENTIAL_REFUSED, RATE_LIMITED, IntegrationHold
from proxy.core.runs import Runs
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.base import INTEGRATION, INTEGRATION_NAME, LinearAdapter
from proxy.integrations.linear.errors import (
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.models import AdapterIssue, LinearIssue
from proxy.operations.search_linear_issues.errors import (
    NotSearched,
    NotSearchedCredentialRefused,
    NotSearchedRateLimited,
)
from proxy.operations.search_linear_issues.models import (
    SearchLinearIssuesRequest,
    SearchLinearIssuesResponse,
)
from proxy.persistence import ProxyStore

_logger = logging.getLogger(__name__)

# What the agent is told while a refusal holds Linear.
_HELD_BY: dict[str, type[NotSearched]] = {
    RATE_LIMITED: NotSearchedRateLimited,
    CREDENTIAL_REFUSED: NotSearchedCredentialRefused,
}


class SearchLinearIssues:
    """A search of the issues Linear's client can see, which changes nothing in Linear."""

    def __init__(
        self,
        *,
        adapter: LinearAdapter,
        store: ProxyStore,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._adapter = adapter
        self._store = store
        self._runs = Runs(store)
        self._hold = IntegrationHold(store, INTEGRATION)
        self.clock = clock

    def search_linear_issues(
        self,
        *,
        request: SearchLinearIssuesRequest,
        caller: CallerIdentity,
    ) -> SearchLinearIssuesResponse:
        """A read-only search of Linear, filed under the run."""
        self._runs.require(request.run_id, caller)
        refusal = self._hold.refusal(self.clock())
        if refusal is not None:
            raise _HELD_BY.get(refusal, NotSearched)(INTEGRATION_NAME)
        issues = [
            LinearIssue.model_validate(issue, from_attributes=True)
            for issue in self._search(request)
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

    def _search(self, request: SearchLinearIssuesRequest) -> list[AdapterIssue]:
        """What Linear found. A refusal of a request Linear certainly did not read holds Linear as
        an operation's would; a search Linear answered shows it took the credential."""
        try:
            found = self._adapter.search_issues(query=request.query, limit=request.limit)
        except LinearRateLimited as error:
            seconds = self._hold.rate_limited(error.retry_after, now=self.clock())
            _logger.warning(
                "%s's rate limit is reached; nothing was searched retry_in_seconds=%s",
                INTEGRATION_NAME,
                seconds,
            )
            raise NotSearchedRateLimited(INTEGRATION_NAME) from None
        except LinearRefusedCredential:
            refusals = self._hold.credential_refused(now=self.clock())
            _logger.error(
                "%s refused the gateway's credential; nothing was searched refusals=%s",
                INTEGRATION_NAME,
                refusals,
            )
            raise NotSearchedCredentialRefused(INTEGRATION_NAME) from None
        except LinearUnavailable:
            _logger.warning("%s cannot be called; nothing was searched", INTEGRATION_NAME)
            raise NotSearched(INTEGRATION_NAME) from None
        self._hold.credential_accepted()
        return found
