"""Creating an issue in Linear, as the core carries it out."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from opentelemetry import trace
from pydantic import ValidationError

from proxy.core.audit import trace_id
from proxy.core.integration_errors import (
    IntegrationBusy,
    IntegrationCredentialRefused,
    IntegrationUnavailable,
    LookupUnsupported,
)
from proxy.core.kinds import Outcome
from proxy.core.operation import stored_request
from proxy.integrations.linear.base import INTEGRATION, INTEGRATION_NAME, LinearAdapter
from proxy.integrations.linear.errors import (
    IssueLookupUnsupported,
    LinearIssueNotFound,
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.models import (
    LINEAR_PRIORITY,
    AdapterIssue,
    LinearIssue,
    priority_name,
)
from proxy.integrations.linear.operation_identity import (
    derived_issue_id,
    operation_description,
    same_description,
)
from proxy.operations.create_linear_issue.models import (
    CreateLinearIssueRequest,
    CreateLinearIssueSuccess,
    PendingProposal,
)
from proxy.persistence import SourceCaseKey, StoredOperation
from proxy.shared.validation import refused_at

_tracer = trace.get_tracer("enterprise-mcp-proxy")


def _translated(error: LinearUnavailable) -> IntegrationUnavailable:
    """Linear's certainty that it acted on nothing, as the core knows it."""
    if isinstance(error, LinearRateLimited):
        return IntegrationBusy(error.retry_after)
    if isinstance(error, LinearRefusedCredential):
        return IntegrationCredentialRefused()
    return IntegrationUnavailable()


def served_target(team_id: str) -> dict[str, str]:
    """The target this gateway creates issues in, as every stored request names it."""
    return {"linear_team_id": team_id}


def operation_payload(request: CreateLinearIssueRequest, team_id: str) -> dict[str, object]:
    """The operation as stored and as hashed: every request field plus the configured target.

    One definition for both, so a field added to the request is bound by the approval hash
    automatically instead of being stored but silently left out of it. A field left at its default
    is left out of both, so adding an optional field to the request changes the identity of no
    request that does not set it.
    """
    return {
        **request.model_dump(mode="json", exclude={"approval"}, exclude_defaults=True),
        "priority": LINEAR_PRIORITY[request.priority],
        **served_target(team_id),
    }


def case_issue_id(case: SourceCaseKey) -> str:
    """The id the issue answering a source case is created under, whichever operation creates it.

    A case is answered by one issue, and Linear refuses a second creation with an id it holds. So
    however late a request arrives, from an operation an operator has since closed or from one in a
    database restored from before it, it cannot create a second issue for its case. The case is
    scoped as its binding is: the same case raised by another caller, or for another team, is
    another case.
    """
    seed = json.dumps(
        ["linear-issue-for-case", case.caller_id, case.target_scope, case.system, case.case_id],
        separators=(",", ":"),
    )
    return derived_issue_id(seed)


def describe_target(request: Mapping[str, Any]) -> str:
    """Where an issue would be created, which the operator approves along with its text."""
    return f"Linear, team {request.get('linear_team_id')}"


class CreateLinearIssue:
    """An issue in the served team, created under the operation's id."""

    # Its operations are stored, and its events named, under this name, which never changes; the
    # tool that proposes it is published under a name of the interface's.
    name = "create_linear_issue"
    # Its operations were keyed before there were kinds, and a retry must find the one it repeats.
    keyed_by_name = False
    integration = INTEGRATION
    integration_name = INTEGRATION_NAME

    def __init__(self, *, adapter: LinearAdapter, team_id: str) -> None:
        self._adapter = adapter
        self._team_id = team_id

    @property
    def client_name(self) -> str:
        return self._adapter.name

    @property
    def target_scope(self) -> str:
        return self._team_id

    @property
    def served_target(self) -> dict[str, str]:
        return served_target(self._team_id)

    def payload(self, request: CreateLinearIssueRequest) -> dict[str, object]:
        return operation_payload(request, self._team_id)

    def target_id(self, case: SourceCaseKey) -> str:
        return case_issue_id(case)

    def describe_target(self, request: Mapping[str, Any]) -> str:
        return describe_target(request)

    def readable(self, request: Mapping[str, Any]) -> bool:
        texts = all(isinstance(request.get(field), str) for field in ("title", "description"))
        return texts and isinstance(request.get("priority"), int)

    def accepted(self, request: Mapping[str, Any]) -> bool:
        """Whether the title and description hold no character the rules for readable text refuse
        today: the characters the operator's pages mark in text stored before those rules."""
        return not any(refused_at(request[field]) for field in ("title", "description"))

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

    def made(self, response: Mapping[str, Any]) -> LinearIssue:
        return LinearIssue.model_validate(response["issue"])

    def replayed(self, response: Mapping[str, Any]) -> CreateLinearIssueSuccess:
        return CreateLinearIssueSuccess.model_validate({**response, "idempotent_replay": True})

    def queued(self, operation: StoredOperation) -> PendingProposal | None:
        try:
            return PendingProposal.model_validate(
                {
                    **(operation.request or {}),
                    "approval_request_id": operation.approval_request_id,
                    "caller_id": operation.caller_id,
                    "created_at": operation.created_at,
                    "expires_at": operation.expires_at,
                }
            )
        except ValidationError:
            return None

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
        request = stored_request(operation, self)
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
