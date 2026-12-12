"""The routing policy agents read before they propose an issue.

It has two parts. When to escalate is the organization's to decide, and a file can replace it. How
a creation is approved describes what the gateway enforces whatever the text says, so the gateway
always adds that part itself: a file cannot tell an agent that approval is not needed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from proxy.core.runs import RunId

POLICY_URI = "support://policies/ticket_routing.md"


class PolicyResourceResponse(BaseModel):
    """Proxy response for policy resource reads."""

    # The run the read is filed under: the one it started, or the one it was given.
    run_id: str
    uri: str
    content: str
    # A digest of `content`, recorded with the read: which policy a run followed.
    version: str


class ReadPolicyRequest(BaseModel):
    run_id: RunId | None = None


# Every run reads the policy, so its length is paid for in every agent's context.
MAX_POLICY_BYTES = 32 * 1024

_ROUTING_RULES = """# Ticket routing policy

## When to escalate

- A customer-facing incident with SLA exposure and no named owner is escalated at priority high,
  even when a related engineering issue already exists.
- Do not open a second ticket for work an existing issue already covers. Say which issue, and
  what it leaves uncovered.
"""

_APPROVAL_RULES = """## How a creation is approved

- Every creation requires an independently authenticated operator decision.
- The MCP caller cannot approve its own proposal.
- Approval binds the exact request, expires, and is single-use.
- Retry with the same arguments; a changed request is a new proposal. Completed results are
  replayed.
- Executing or unknown operations must be inspected by the operator, never recreated.
"""


@dataclass(frozen=True)
class RoutingPolicy:
    """The policy in force, and the version its readers are recorded under."""

    content: str

    @property
    def version(self) -> str:
        """A digest of the text: the same text is the same version wherever it is served."""
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()[:12]


def load_policy(path: Path | None) -> RoutingPolicy:
    """The policy with the routing rules in `path`, or the built-in ones without a path.

    Read once, at startup. A file that cannot be used stops the gateway: falling back to other
    rules than the ones configured would go unnoticed.
    """
    rules = _ROUTING_RULES
    if path is not None:
        try:
            data = path.read_bytes()
            rules = data.decode("utf-8-sig").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError):
            raise ValueError("MCP_POLICY_FILE must name a readable UTF-8 text file") from None
        if len(data) > MAX_POLICY_BYTES:
            raise ValueError(f"MCP_POLICY_FILE must hold at most {MAX_POLICY_BYTES} bytes")
        if not rules.strip():
            raise ValueError("MCP_POLICY_FILE must not be empty")
    return RoutingPolicy(content=f"{rules.strip()}\n\n{_APPROVAL_RULES}")
