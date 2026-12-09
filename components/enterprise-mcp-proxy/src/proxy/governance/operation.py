"""What identifies one governed creation, and what an approval of it is bound to."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from proxy.errors import OperationConflict
from proxy.integrations.linear.operation_identity import derived_issue_id
from proxy.models import LINEAR_PRIORITY, CreateLinearIssueRequest, LinearIssue
from proxy.persistence import OperationState, SourceCaseKey, StoredOperation
from proxy.settings import ProxySettings

# A call to Linear gives up after well under a minute. One that claimed its operation this long ago
# and has not finished was most likely cut off by a stop. A replica paused meanwhile can still send
# it when it resumes, which is why an operation's issue id belongs to its source case.
LONGEST_CALL = timedelta(minutes=5)

# An operation the proxy cannot speak for: it either holds the adapter call or ended in an
# outcome nobody observed. Both block creation until an operator reconciles them.
IN_FLIGHT_STATES = frozenset({OperationState.executing, OperationState.unknown})


@dataclass(frozen=True)
class OperationIdentity:
    """What identifies one governed creation, derived from the request rather than supplied.

    At-most-once dispatch holds per key, so a caller free to choose the key would be free to ask
    for a second operation by changing it — a control resting on the client behaving well. The
    key is a function of who is calling and of the exact request, which makes an identical retry
    the same operation by construction, and any changed argument a new proposal needing its own
    operator decision.
    """

    request_hash: str
    key: str


def identify(
    request: CreateLinearIssueRequest, *, caller_id: str, settings: ProxySettings
) -> OperationIdentity:
    serialized = json.dumps(
        operation_payload(request, settings), sort_keys=True, separators=(",", ":")
    )
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    key = hashlib.sha256(f"{caller_id}\n{request_hash}".encode()).hexdigest()
    return OperationIdentity(request_hash=request_hash, key=key)


def operation_payload(
    request: CreateLinearIssueRequest, settings: ProxySettings
) -> dict[str, object]:
    """The operation as stored and as hashed: every request field plus the configured target.

    One definition for both, so a field added to the request is bound by the approval hash
    automatically instead of being stored but silently left out of it. A field left at its default
    is left out of both, so adding an optional field to the request changes the identity of no
    request that does not set it.
    """
    return {
        **request.model_dump(mode="json", exclude={"approval"}, exclude_defaults=True),
        "priority": LINEAR_PRIORITY[request.priority],
        **served_target(settings),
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
        ["linear-issue-for-case", case.caller_id, case.linear_team_id, case.system, case.case_id],
        separators=(",", ":"),
    )
    return derived_issue_id(seed)


def served_target(settings: ProxySettings) -> dict[str, str]:
    """The target this gateway creates issues in, as every stored request names it."""
    return {"linear_team_id": settings.linear.team_id}


def is_served(request: Mapping[str, Any], settings: ProxySettings) -> bool:
    """Whether a stored request was made for the target this gateway serves."""
    return all(request.get(field) == value for field, value in served_target(settings).items())


def created_issue(operation: StoredOperation) -> LinearIssue | None:
    """The issue a completed operation created, or None."""
    if operation.state is not OperationState.completed or operation.response is None:
        return None
    return LinearIssue.model_validate(operation.response["issue"])


def describe_target(request: Mapping[str, Any]) -> str:
    """Where an issue would be created, which the operator approves along with its text."""
    return f"Linear, team {request.get('linear_team_id')}"


def readable_request(operation: StoredOperation) -> dict[str, Any] | None:
    """The stored request, or None if it does not hold what every request does."""
    request = operation.request or {}
    texts = all(isinstance(request.get(field), str) for field in ("run_id", "title", "description"))
    return request if texts and isinstance(request.get("priority"), int) else None


def stored_request(operation: StoredOperation) -> dict[str, Any]:
    """The request as it was stored when the proposal was made, and as an operator decided it."""
    request = readable_request(operation)
    if request is None:
        raise OperationConflict(
            "Proposal has no stored request that can be read; inspect the operation"
        )
    return request
