"""What a kind of operation gives the core, so the core carries it out without knowing what it
reaches.

The core claims an operation, calls `execute` once, and records the `Outcome` with the event that
says how it came to be. A kind translates its integration's errors into those of
`proxy.core.integration_errors`: they alone say a call acted on nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeVar

from pydantic import BaseModel

from proxy.persistence import StoredOperation

ResultT_co = TypeVar("ResultT_co", bound=BaseModel, covariant=True)
FoundT = TypeVar("FoundT")


@dataclass(frozen=True)
class Outcome(Generic[ResultT_co]):
    """What an operation made, as it is recorded and returned."""

    # How people name what it made, which the audit event records: for an issue, its identifier.
    reference: str
    # Its result, stored with the operation and returned to whoever asks for it.
    response: ResultT_co


class OperationKind(Protocol[FoundT, ResultT_co]):
    """One kind of operation that changes something outside the gateway."""

    @property
    def tool_name(self) -> str:
        """The tool that proposes it, under which its operations are stored."""

    @property
    def integration(self) -> str:
        """The service it reaches, whose hold every replica shares."""

    @property
    def client_name(self) -> str:
        """The client that reaches it, as results and logs name it."""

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
        """What `execute` returned, as the operation's result."""
