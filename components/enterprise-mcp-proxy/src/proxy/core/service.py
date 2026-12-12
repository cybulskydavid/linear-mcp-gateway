"""The gateway's parts, which `proxy.server` puts together, and what agents read of it.

An agent's request becomes a proposal in `proposals`. What operators decide about it is
`decisions`. Carrying an approved one out is `execution`; settling an outcome nobody saw is
`settlement`. All four are in this package; which kinds they serve is `proxy.server`'s choice.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from proxy.core.audit import record_event
from proxy.core.decisions import Decisions
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind, GovernedRequest
from proxy.core.policy import RoutingPolicy
from proxy.core.proposals import ProposalIntake
from proxy.core.runs import Runs
from proxy.core.settlement import Settlements
from proxy.identity.persons import CallerIdentity
from proxy.models import (
    AUDIT_TRAIL_PAGE_DEFAULT,
    POLICY_URI,
    MadeT,
    PolicyResourceResponse,
    QueuedT,
    TraceEvent,
    TraceResponse,
)
from proxy.persistence import ProxyStore
from proxy.settings import ProxySettings

RequestT = TypeVar("RequestT", bound=GovernedRequest)
ResultT = TypeVar("ResultT", bound=BaseModel)


@dataclass(frozen=True)
class ProxyService(Generic[RequestT, MadeT, ResultT, QueuedT]):
    """The gateway's parts, as `proxy.server` put them together, and the agents' reads of the
    policy and of a run's audit trail.

    `proposals` and `execution` take an agent's request of the kind it proposes (`RequestT`) and
    carry it out, answering with `ResultT` and what the operation made (`MadeT`). `executions`
    holds the execution of each kind, by the kind's name. `settlement` settles a stored operation,
    and `decisions` decides it and lists it for operators (`QueuedT`), through its own kind's. They
    share `settings`, `store` and `runs`.
    """

    settings: ProxySettings
    store: ProxyStore
    runs: Runs
    policy: RoutingPolicy
    execution: OperationExecution[RequestT, Any, MadeT, ResultT]
    proposals: ProposalIntake[RequestT, MadeT, ResultT]
    executions: ByKind[OperationExecution[Any, Any, Any, Any]]
    settlement: Settlements
    decisions: Decisions[MadeT, QueuedT]

    def read_policy(
        self, *, caller: CallerIdentity, run_id: str | None = None
    ) -> PolicyResourceResponse:
        """The policy in force, its read filed under the run. Without a run id, a run starts here:
        every escalation begins by reading the policy."""
        if run_id is not None:
            self.runs.require(run_id, caller)
        with self.store.transaction() as transaction:
            if run_id is None:
                run_id = self.runs.start(caller, into=transaction)
            record_event(
                transaction,
                "policy.read",
                run_id=run_id,
                caller_id=caller.user_id,
                details={"uri": POLICY_URI, "version": self.policy.version},
                protocol_version=caller.protocol_version,
            )
        return PolicyResourceResponse(
            run_id=run_id, uri=POLICY_URI, content=self.policy.content, version=self.policy.version
        )

    def get_trace(
        self,
        *,
        run_id: str,
        caller: CallerIdentity,
        after: int | None = None,
        limit: int = AUDIT_TRAIL_PAGE_DEFAULT,
    ) -> TraceResponse:
        """Return one page of the events of this run that this caller caused.

        The gateway hands run ids out, but an id travels in a host's requests and transcripts, and
        runs started before revision `0002` keep the ids their callers chose. The events carry the
        operator's justification, so the scope is the caller rather than the run: reading someone
        else's audit trail must not be a matter of knowing their run's id. A page holds at most
        `limit` events, and `next_after` says where the next one starts while the trail continues.
        """
        # One row more than the page tells whether another page follows, without counting.
        rows = self.store.list_events_for_run(
            run_id, caller.user_id, after=after or 0, limit=limit + 1
        )
        page = rows[:limit]
        events = [
            TraceEvent(
                event_id=event["id"],
                created_at=event["created_at"],
                run_id=event["run_id"],
                trace_id=event["trace_id"],
                caller_id=event["caller_id"],
                event_type=event["event_type"],
                details=event["details"],
            )
            for event in page
        ]
        next_after = page[-1]["id"] if len(rows) > limit else None
        return TraceResponse(run_id=run_id, events=events, next_after=next_after)
