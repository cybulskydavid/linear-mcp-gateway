"""The gateway's boundaries: MCP, the agent's REST endpoints, and the operator's pages."""

from typing import TypeAlias

from proxy.core.service import ProxyService
from proxy.integrations.linear.models import LinearIssue
from proxy.operations.create_linear_issue.models import (
    CreateLinearIssueRequest,
    CreateLinearIssueSuccess,
    PendingProposal,
)

# The gateway the boundaries serve: the kind an agent proposes through them creates a Linear issue.
LinearGateway: TypeAlias = ProxyService[
    CreateLinearIssueRequest, LinearIssue, CreateLinearIssueSuccess, PendingProposal
]
