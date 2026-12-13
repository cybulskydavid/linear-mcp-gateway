"""What identifies one governed creation, and what an approval of it is bound to."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, Protocol, TypeVar

from pydantic import Field

from proxy.core.errors import OperationConflict
from proxy.persistence import OperationState, StoredOperation
from proxy.shared.validation import READABLE, STORABLE

Justification = Annotated[str, Field(min_length=3, max_length=500, pattern=r"\S"), READABLE]


# An id a caller or an operator hands back, to name an approval or an issue.
ReferenceId = Annotated[str, Field(min_length=1, max_length=128), STORABLE]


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
    payload: dict[str, object], *, caller_id: str, kind_name: str | None
) -> OperationIdentity:
    """The identity of the request whose stored form, as its kind gives it, is `payload`.

    One form for both storing and hashing, so a field added to the request is bound by the
    approval hash automatically instead of being stored but silently left out of it.

    `kind_name` is part of the key, so two kinds' requests of the same form from one caller are
    two operations. `None` keys a request as every operation was keyed before there were kinds,
    for the one kind whose operations were stored then.
    """
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    if kind_name is None:
        keyed = f"{caller_id}\n{request_hash}"
    else:
        # A JSON array holds no raw line break and the line above always does, so no key with a
        # kind's name can be one without.
        keyed = json.dumps([kind_name, caller_id, request_hash], separators=(",", ":"))
    key = hashlib.sha256(keyed.encode()).hexdigest()
    return OperationIdentity(request_hash=request_hash, key=key)


def is_served(request: Mapping[str, Any], served_target: Mapping[str, str]) -> bool:
    """Whether a stored request was made for the target this gateway serves, as its kind names
    it."""
    return all(request.get(field) == value for field, value in served_target.items())


MadeT_co = TypeVar("MadeT_co", covariant=True)
MadeT = TypeVar("MadeT")

# Said when a kind of operation is asked to act on another kind's operation.
OTHER_KIND = (
    "The operation was stored for another kind of operation and cannot be acted on here; "
    "inspect the operation"
)


class NamesItsOperations(Protocol):
    """What tells an operation's kind from the others: the name its operations are stored under."""

    @property
    def name(self) -> str: ...


def of_kind(operation: StoredOperation, kind: NamesItsOperations) -> bool:
    """Whether the operation is of this kind. Only its own kind reads its request and its result,
    carries it out or settles it: another's fields can mean something else."""
    return operation.tool_name == kind.name


class ReadsResults(NamesItsOperations, Protocol[MadeT_co]):
    """What `created` needs of an operation's kind."""

    def made(self, response: Mapping[str, Any]) -> MadeT_co: ...


def created(operation: StoredOperation, kind: ReadsResults[MadeT]) -> MadeT | None:
    """What a completed operation of this kind made, or None; refuses another kind's."""
    if not of_kind(operation, kind):
        raise OperationConflict(OTHER_KIND)
    if operation.state is not OperationState.completed or operation.response is None:
        return None
    return kind.made(operation.response)


class ReadsRequests(NamesItsOperations, Protocol):
    """What knows the fields a stored request of its kind holds: the operation's kind."""

    def readable(self, request: Mapping[str, Any]) -> bool: ...


def readable_request(operation: StoredOperation, kind: ReadsRequests) -> dict[str, Any] | None:
    """The stored request, or None if the operation is of another kind, or its request does not
    hold what every request of its kind does: the run it was made in, and what the kind reads."""
    if not of_kind(operation, kind):
        return None
    request = operation.request or {}
    return request if isinstance(request.get("run_id"), str) and kind.readable(request) else None


def stored_request(operation: StoredOperation, kind: ReadsRequests) -> dict[str, Any]:
    """The request as it was stored when the proposal was made, and as an operator decided it;
    refuses another kind's operation, and one whose request cannot be read."""
    if not of_kind(operation, kind):
        raise OperationConflict(OTHER_KIND)
    request = readable_request(operation, kind)
    if request is None:
        raise OperationConflict(
            "Proposal has no stored request that can be read; inspect the operation"
        )
    return request
