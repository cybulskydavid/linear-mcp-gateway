"""Linear adapter interface for proxy tool execution."""

from __future__ import annotations

from abc import ABC, abstractmethod

from proxy.integrations.linear.errors import IssueLookupUnsupported
from proxy.integrations.linear.models import AdapterIssue

# Linear, as the gateway's hold on every call to it is stored, and as people know it.
INTEGRATION = "linear"
INTEGRATION_NAME = "Linear"


class LinearAdapter(ABC):
    """Contract for search and create operations against Linear-like backends."""

    name: str

    def close(self) -> None:  # noqa: B027 - optional for adapters without resources
        """Release resources held by the adapter. Most adapters hold none."""

    def ensure_ready(self) -> None:  # noqa: B027 - optional for adapters ready to use
        """Prepare local prerequisites for a call, such as obtaining credentials.

        Called before an operation is claimed. Raise `LinearUnavailable` if preparation fails
        before sending the operation. The backend checks access when it receives the operation.
        """

    def get_issue(self, issue_id: str) -> AdapterIssue:  # noqa: ARG002 - optional lookup
        """Look up by UUID or identifier, returning the issue's UUID and team for reconciliation.

        Raise `LinearIssueNotFound` only when the backend says the issue is not visible.
        Adapters without lookup raise `IssueLookupUnsupported`.
        """
        raise IssueLookupUnsupported()

    @abstractmethod
    def search_issues(self, *, query: str, limit: int) -> list[AdapterIssue]:
        """Return at most `limit` issues for this search."""
        raise NotImplementedError

    @abstractmethod
    def create_issue(
        self,
        *,
        title: str,
        description: str,
        priority: int,
        issue_id: str,
        idempotency_key: str,
    ) -> AdapterIssue:
        """Create an issue under the UUID `issue_id`, marked as the operation `idempotency_key`'s.

        Adapters that support reconciliation must give the issue that UUID, confirm it in the
        result, and never create a second issue with it. Raise `LinearUnavailable` only if no issue
        could have been created, so the gateway can safely retry.
        """
        raise NotImplementedError
