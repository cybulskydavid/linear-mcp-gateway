"""What a kind of operation gives the core, so the core carries it out without knowing what it
reaches.

The core claims an operation, calls `execute` once, and records the `Outcome` with the event that
says how it came to be. A kind translates its integration's errors into those of
`proxy.core.integration_errors`: they alone say a call acted on nothing.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Generic, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from proxy.core.errors import OperationConflict
from proxy.core.operation import OTHER_KIND, ReferenceId
from proxy.persistence import SourceCaseKey, StoredOperation


class ApprovalPayload(BaseModel):
    """Approval details submitted on retry for mutating calls."""

    approval_request_id: ReferenceId


class SourceCase(BaseModel):
    """The case in another system that a creation answers, such as one Sentry issue in one release.

    Supplied by the caller, so it is correlation, not evidence: it decides which proposals count
    as the same case, never whether one is allowed. Every creation names one, so the same incident
    proposed again, in another run or in other words, is recognised.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    system: str = Field(min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9-]*$")
    # Printable ASCII without spaces: enough for issue keys, numeric ids and `key@release`.
    case_id: str = Field(min_length=1, max_length=200, pattern=r"^[\x21-\x7e]+$")


# What an operation made, as the agent and operators are shown it: for a created issue, the issue.
MadeT = TypeVar("MadeT", bound=BaseModel)


class GovernedRequest(Protocol):
    """What the core reads of an agent's request, whatever its kind."""

    @property
    def run_id(self) -> str:
        """The run the request is made in."""

    @property
    def source(self) -> SourceCase:
        """The case in another system it answers."""

    @property
    def approval(self) -> ApprovalPayload | None:
        """The approval a retry names, if it is one."""


RequestT_contra = TypeVar("RequestT_contra", bound=GovernedRequest, contravariant=True)
ResultT_co = TypeVar("ResultT_co", bound=BaseModel, covariant=True)
MadeT_co = TypeVar("MadeT_co", bound=BaseModel, covariant=True)
FoundT = TypeVar("FoundT")
QueuedT_co = TypeVar("QueuedT_co", bound=BaseModel, covariant=True)


@dataclass(frozen=True)
class Outcome(Generic[ResultT_co]):
    """What an operation made, as it is recorded and returned."""

    # How people name what it made, which the audit event records: for an issue, its identifier.
    reference: str
    # Its result, stored with the operation and returned to whoever asks for it.
    response: ResultT_co


class OperationKind(Protocol[RequestT_contra, FoundT, MadeT_co, ResultT_co]):
    """One kind of operation that changes something outside the gateway."""

    @property
    def name(self) -> str:
        """The kind's name, which never changes: its operations are stored under it (in the column
        `tool_name`), its audit events are named by it, and its reports read them by it. The tool
        that proposes it is published under a name of the interface's, which can change."""

    @property
    def integration(self) -> str:
        """The service it reaches, whose hold every replica shares."""

    @property
    def integration_name(self) -> str:
        """That service as people know it, such as `Linear`: what the agent and operators are told
        could not be reached."""

    @property
    def client_name(self) -> str:
        """The client that reaches it, as results and logs name it."""

    # -- What an operation is aimed at -----------------------------------------------------------

    @property
    def target_scope(self) -> str:
        """Where this gateway's operations of the kind land, such as a team: a source case is
        scoped by it."""

    @property
    def keyed_by_name(self) -> bool:
        """Whether the keys of the kind's operations hold its name, so another kind's request of
        the same form from the same caller is another operation. Every kind's do but the one whose
        operations were stored before there were kinds: changed, their keys would make the retry
        of an operation stored then a second proposal."""

    @property
    def served_target(self) -> Mapping[str, str]:
        """The fields every stored request of the kind names its target with, and the values this
        gateway serves. A request that names another target is not carried out here."""

    def payload(self, request: RequestT_contra) -> dict[str, object]:
        """The request as it is stored and hashed: what the operator approves, and binds.

        A field left at its default is left out, so a field added with a default changes the
        identity of no request that does not set it.
        """

    def target_id(self, case: SourceCaseKey) -> str:
        """The id what answers `case` is made under, whichever operation makes it, so the
        integration refuses a second one."""

    def describe_target(self, request: Mapping[str, Any]) -> str:
        """Where a stored request would act, which the operator approves along with it."""

    def readable(self, request: Mapping[str, Any]) -> bool:
        """Whether a stored request holds every field the kind reads from it, of its type. One that
        does not is neither decided nor carried out."""

    def accepted(self, request: Mapping[str, Any]) -> bool:
        """Whether a stored request, one `readable` takes, holds nothing the rules for an agent's
        request refuse today. One stored before a rule refused part of it can be shown and
        rejected, but is neither approved nor carried out, whoever approved it before, and a
        request without that part takes its source case over."""

    # -- Carrying an operation out ---------------------------------------------------------------

    def ready(self) -> None:
        """Prepare a call, such as obtaining a credential, before the operation is claimed.

        Raise `IntegrationUnavailable` if the call cannot be made.
        """

    def execute(
        self, operation: StoredOperation, request: Mapping[str, Any], *, operation_key: str
    ) -> FoundT:
        """Carry out the stored, approved `request` once, and return what the integration made.

        Raise `IntegrationUnavailable` only if the integration certainly acted on nothing.
        """

    def outcome(self, found: FoundT, *, run_id: str) -> Outcome[ResultT_co]:
        """What `execute` or `find` returned, as the operation's result."""

    def made(self, response: Mapping[str, Any]) -> MadeT_co:
        """What a completed operation made, read back from the result it stored: what the agent
        and operators are shown of it."""

    def replayed(self, response: Mapping[str, Any]) -> ResultT_co:
        """The result a completed operation stored, as a retry of its request gets it again:
        marked as a replay."""

    # -- Settling an operation whose outcome nobody observed ------------------------------------

    def find(self, target_id: str) -> FoundT | None:
        """Look up what `target_id` names in the integration.

        None only when the integration answered that it has none the gateway may see. Raise
        `LookupUnsupported` if the client cannot look anything up, and anything else when the
        integration cannot say.
        """

    def made_by(self, found: FoundT, operation: StoredOperation) -> bool:
        """Whether `found` is what `operation` made: only the id the gateway gave it shows that."""

    def differences(self, found: FoundT, operation: StoredOperation) -> list[str]:
        """What `found` says now that the operator did not approve, in words for a person."""

    def describe(self, found: FoundT) -> str:
        """`found` named for a person, with where to see it if there is a place."""


class ListsProposals(Protocol[QueuedT_co]):
    """What the operator's queue needs of a kind of operation."""

    def queued(self, operation: StoredOperation) -> QueuedT_co | None:
        """A proposal waiting for a decision, as the operator's queue lists it; None if its stored
        request cannot be read."""


# A part of the core that acts on one kind's operations, such as its execution or its settlement.
PartT = TypeVar("PartT")
RoutedT_co = TypeVar("RoutedT_co", covariant=True)


@dataclass(frozen=True)
class Routed(Generic[RoutedT_co]):
    """What the part of an operation's own kind returned, with the name of that kind, which chose
    the part: whoever shows the result knows its kind without reading the operation again."""

    kind: str
    result: RoutedT_co


class ByKind(Generic[PartT]):
    """One part of the core for each kind of operation, by the kind's name.

    A stored operation reaches its own kind's part, chosen by the name it is filed under, and one
    of a kind there is no part for is refused. Put together once, from the kinds `proxy.server`
    gives the service, and read-only after.
    """

    def __init__(self, parts: Mapping[str, PartT]) -> None:
        self._parts: Mapping[str, PartT] = MappingProxyType(dict(parts))

    def of(self, operation: StoredOperation) -> PartT:
        """The part of the operation's own kind; refuses an operation of any other."""
        part = self.get(operation)
        if part is None:
            raise OperationConflict(OTHER_KIND)
        return part

    def get(self, operation: StoredOperation) -> PartT | None:
        """The part of the operation's own kind; None if no kind here has the name it is filed
        under."""
        return self._parts.get(operation.tool_name)

    def named(self, name: str) -> PartT:
        """The part of the kind with this name, which must be one of them."""
        return self._parts[name]

    def __iter__(self) -> Iterator[PartT]:
        return iter(self._parts.values())
