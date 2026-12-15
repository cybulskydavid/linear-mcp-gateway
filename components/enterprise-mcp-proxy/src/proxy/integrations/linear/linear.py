"""Fixed-team Linear GraphQL adapter without automatic mutation retries.

It authenticates as the gateway's own Linear application with a client-credentials token.
A request can be sent again once after Linear refuses it with 401 before reading it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx2
from pydantic import SecretStr

from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import (
    LinearGraphQLResponseError,
    LinearIssueIdMismatch,
    LinearIssueNotFound,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.linear_auth import LinearAppToken
from proxy.integrations.linear.linear_config import validate_linear_connection
from proxy.integrations.linear.linear_responses import (
    IssueCreateResult,
    IssueSearchResult,
    LinearIssueResponse,
    graphql_data,
    is_issue_not_found,
)
from proxy.integrations.linear.models import AdapterIssue
from proxy.integrations.linear.operation_identity import operation_description
from proxy.observability.outbound import outbound_client, traced_request

# Every query includes the issue identity, browser URL and team for response validation.
_SUMMARY_FIELDS = "id identifier title priority url team { id }"
_SEARCH_QUERY = (
    "query Search($filter: IssueFilter!, $limit: Int!) "
    "{ issues(filter: $filter, first: $limit) { nodes { " + _SUMMARY_FIELDS + " } } }"
)
_ISSUE_QUERY = (
    "query Issue($id: String!) { issue(id: $id) { " + _SUMMARY_FIELDS + " description } }"
)
_CREATE_MUTATION = (
    "mutation Create($input: IssueCreateInput!) "
    "{ issueCreate(input: $input) { success issue { " + _SUMMARY_FIELDS + " } } }"
)


# The transport raises these only while it waits for a connection or opens one, TLS included, so
# no byte of the request left. Any other failure may follow a request Linear received.
_NOT_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
_GRAPHQL_URL = "https://api.linear.app/graphql"


class LinearGraphQLAdapter(LinearAdapter):
    """Calls only the configured Linear team as the gateway's application."""

    name = "LINEAR"

    def __init__(
        self,
        team_id: str,
        *,
        client_id: str | None,
        client_secret: SecretStr | None,
        transport: httpx2.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        client_id, client_secret = validate_linear_connection(team_id, client_id, client_secret)
        self.team_id = team_id
        self._client = outbound_client(20.0, transport=transport)
        self._credential = LinearAppToken(self._client, client_id, client_secret, clock)

    def close(self) -> None:
        self._client.close()

    def ensure_ready(self) -> None:
        """Reuse the cached app token until renewal is due, or obtain one from Linear."""
        self._credential.authorization()

    def _request(self, operation: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        authorization = self._credential.authorization()
        response = self._post(operation, query, variables, authorization)
        if response.status_code == 401:  # noqa: PLR2004 - HTTP 401, a refused credential
            # Linear checks credentials before executing the operation, so one resend is safe.
            authorization = self._credential.authorization(rejected=authorization)
            response = self._post(operation, query, variables, authorization, resend_count=1)
        if response.status_code == 401:  # noqa: PLR2004 - HTTP 401, a refused credential
            raise LinearRefusedCredential()
        return graphql_data(response)

    def _post(
        self,
        operation: str,
        query: str,
        variables: dict[str, Any],
        authorization: str,
        *,
        resend_count: int = 0,
    ) -> httpx2.Response:
        try:
            # The document is fixed in source. All caller input is sent separately as variables.
            return traced_request(
                self._client,
                "POST",
                _GRAPHQL_URL,
                span_name=f"linear.graphql {operation}",
                attributes={
                    "graphql.operation.name": operation,
                    "graphql.document": query,
                    "http.request.resend_count": resend_count,
                },
                json={"query": query, "variables": variables},
                headers={"Authorization": authorization},
            )
        except _NOT_SENT:
            raise LinearUnavailable() from None

    def _to_adapter_issue(self, issue: LinearIssueResponse) -> AdapterIssue:
        if (
            str(issue.team.id) != self.team_id
            or issue.url.scheme != "https"
            or issue.url.host != "linear.app"
        ):
            raise RuntimeError("Linear returned an issue outside the configured boundary")
        return AdapterIssue(
            issue_id=issue.identifier,
            title=issue.title,
            priority=issue.priority,
            uuid=str(issue.id),
            url=str(issue.url),
            description=issue.description,
            team_id=str(issue.team.id),
        )

    def search_issues(self, *, query: str, limit: int) -> list[AdapterIssue]:
        result = self._request(
            "Search",
            _SEARCH_QUERY,
            {
                "filter": {
                    "team": {"id": {"eq": self.team_id}},
                    "or": [
                        {"title": {"containsIgnoreCase": query}},
                        {"description": {"containsIgnoreCase": query}},
                    ],
                },
                "limit": limit,
            },
        )
        issues = IssueSearchResult.model_validate(result.get("issues"))
        return [self._to_adapter_issue(issue) for issue in issues.nodes][:limit]

    def get_issue(self, issue_id: str) -> AdapterIssue:
        try:
            result = self._request("Issue", _ISSUE_QUERY, {"id": issue_id})
        except (LinearGraphQLResponseError, httpx2.HTTPStatusError) as error:
            if is_issue_not_found(error):
                raise LinearIssueNotFound() from None
            raise
        issue = LinearIssueResponse.model_validate(result.get("issue"))
        return self._to_adapter_issue(issue)

    def create_issue(
        self,
        *,
        title: str,
        description: str,
        priority: int,
        issue_id: str,
        idempotency_key: str,
    ) -> AdapterIssue:
        result = self._request(
            "Create",
            _CREATE_MUTATION,
            {
                "input": {
                    "id": issue_id,
                    "teamId": self.team_id,
                    "title": title,
                    "description": operation_description(description, idempotency_key),
                    "priority": priority,
                }
            },
        )
        creation = IssueCreateResult.model_validate(result.get("issueCreate"))
        if not creation.success or creation.issue is None:
            raise RuntimeError("Linear did not confirm issue creation")
        issue = self._to_adapter_issue(creation.issue)
        if issue.uuid != issue_id:
            raise LinearIssueIdMismatch("Linear returned a different issue UUID than requested")
        return issue
