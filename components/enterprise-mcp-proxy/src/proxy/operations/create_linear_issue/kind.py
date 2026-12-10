"""Creating an issue in Linear, as the core carries it out."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from opentelemetry import trace

from proxy.core.execution import issue_outcome
from proxy.core.integration_errors import (
    IntegrationBusy,
    IntegrationCredentialRefused,
    IntegrationUnavailable,
)
from proxy.core.kinds import Outcome
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import (
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.models import AdapterIssue
from proxy.models import CreateLinearIssueSuccess
from proxy.persistence import StoredOperation

_tracer = trace.get_tracer("enterprise-mcp-proxy")


def _translated(error: LinearUnavailable) -> IntegrationUnavailable:
    """Linear's certainty that it acted on nothing, as the core knows it."""
    if isinstance(error, LinearRateLimited):
        return IntegrationBusy(error.retry_after)
    if isinstance(error, LinearRefusedCredential):
        return IntegrationCredentialRefused()
    return IntegrationUnavailable()


class CreateLinearIssue:
    """An issue in the served team, created under the operation's id."""

    tool_name = "create_linear_issue"
    integration = "linear"

    def __init__(self, *, adapter: LinearAdapter, team_id: str) -> None:
        self._adapter = adapter
        self._team_id = team_id

    @property
    def client_name(self) -> str:
        return self._adapter.name

    def ready(self) -> None:
        try:
            self._adapter.ensure_ready()
        except LinearUnavailable as error:
            raise _translated(error) from None

    def execute(
        self, operation: StoredOperation, request: Mapping[str, Any], *, operation_key: str
    ) -> AdapterIssue:
        # Translated outside the span, which records the error Linear's client raised.
        try:
            with _tracer.start_as_current_span("linear.create_issue") as span:
                span.set_attribute("linear.team_id", self._team_id)
                issue = self._adapter.create_issue(
                    title=request["title"],
                    description=request["description"],
                    # Stored on Linear's own scale.
                    priority=request["priority"],
                    issue_id=operation.target_id,
                    idempotency_key=operation_key,
                )
                span.set_attribute("linear.issue_id", issue.issue_id)
        except LinearUnavailable as error:
            raise _translated(error) from None
        return issue

    def outcome(self, found: AdapterIssue, *, run_id: str) -> Outcome[CreateLinearIssueSuccess]:
        return issue_outcome(found, run_id=run_id, client_name=self.client_name)
