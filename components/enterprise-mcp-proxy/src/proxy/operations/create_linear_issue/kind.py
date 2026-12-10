"""Creating an issue in Linear, as the core carries it out."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from opentelemetry import trace

from proxy.core.audit import trace_id
from proxy.core.integration_errors import (
    IntegrationBusy,
    IntegrationCredentialRefused,
    IntegrationUnavailable,
    LookupUnsupported,
)
from proxy.core.kinds import Outcome
from proxy.core.operation import stored_request
from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import (
    IssueLookupUnsupported,
    LinearIssueNotFound,
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.models import AdapterIssue
from proxy.integrations.linear.operation_identity import operation_description, same_description
from proxy.models import CreateLinearIssueSuccess, LinearIssue, priority_name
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
        response = CreateLinearIssueSuccess(
            status="ok",
            trace_id=trace_id(run_id),
            adapter=self.client_name,
            issue=LinearIssue.model_validate(found, from_attributes=True),
        )
        return Outcome(reference=found.issue_id, response=response)

    def find(self, target_id: str) -> AdapterIssue | None:
        try:
            return self._adapter.get_issue(target_id)
        except IssueLookupUnsupported:
            raise LookupUnsupported() from None
        except LinearIssueNotFound:
            return None

    def made_by(self, found: AdapterIssue, operation: StoredOperation) -> bool:
        # The gateway's team, and the UUID it gave the issue: the title, the text and the
        # operation's line in it can be copied.
        return found.team_id == self._team_id and found.uuid == operation.target_id

    def differences(self, found: AdapterIssue, operation: StoredOperation) -> list[str]:
        request = stored_request(operation)
        differences = []
        if found.title != request["title"]:
            differences.append(f"title: approved {request['title']!r}, now {found.title!r}")
        if found.priority != request["priority"]:
            approved, now = priority_name(request["priority"]), priority_name(found.priority)
            differences.append(f"priority: approved {approved}, now {now}")
        expected = operation_description(request["description"], operation.idempotency_key)
        if not same_description(found.description, expected):
            differences.append("description: changed since it was approved")
        return differences

    def describe(self, found: AdapterIssue) -> str:
        where = f" ({found.url})" if found.url else ""
        return f"{found.issue_id}{where}"
