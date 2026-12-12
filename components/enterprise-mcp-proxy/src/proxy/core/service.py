"""What agents may ask of the gateway, and the parts that answer it.

An agent's creation becomes a proposal in `proposals`. What operators decide about it is
`decisions`. Carrying an approved one out in Linear is `execution`; settling an outcome nobody saw
is `settlement`. All four are in this package.
"""

from __future__ import annotations

from typing import Any, Generic, Protocol, TypeVar

from proxy.core.audit import record_event
from proxy.core.decisions import Decisions, OperatorDecisions
from proxy.core.execution import OperationExecution
from proxy.core.kinds import ByKind, ListsProposals, OperationKind
from proxy.core.policy import load_policy
from proxy.core.proposals import ProposalIntake
from proxy.core.runs import Runs
from proxy.core.settlement import OperationSettlement, Settlements
from proxy.identity.persons import CallerIdentity
from proxy.models import (
    AUDIT_TRAIL_PAGE_DEFAULT,
    POLICY_URI,
    CreateLinearIssueRequest,
    CreateLinearIssueSuccess,
    MadeT,
    PendingProposal,
    PolicyResourceResponse,
    SearchLinearIssuesRequest,
    SearchLinearIssuesResponse,
    TraceEvent,
    TraceResponse,
)
from proxy.persistence import ProxyStore
from proxy.settings import ProxySettings

# What the creation's call made. Bound when the service is put together, so `proxy.server` cannot
# give it a kind whose `execute` returns what its `outcome` does not take.
FoundT = TypeVar("FoundT")


class IssueSearch(Protocol):
    """The read-only search an agent may run, which `proxy.server` chooses."""

    def __call__(
        self, *, request: SearchLinearIssuesRequest, caller: CallerIdentity
    ) -> SearchLinearIssuesResponse: ...


class ProxyService(Generic[MadeT]):
    """Answers the agents' read-only operations, and puts the gateway's parts together.

    `proposals`, `decisions`, `execution` and `settlement` share its state. `creation` is the kind
    of operation an approval carries out, `queue` lists its proposals for operators, and `search` is
    the search an agent runs; `proxy.server` chooses them. `executions` holds the execution of each
    kind, by the kind's name; `settlement` settles a stored operation, and `decisions` decides it
    and lists it for operators, through its own kind's.
    """

    def __init__(
        self,
        *,
        settings: ProxySettings,
        store: ProxyStore,
        search: IssueSearch,
        creation: OperationKind[CreateLinearIssueRequest, FoundT, MadeT, CreateLinearIssueSuccess],
        queue: ListsProposals[PendingProposal],
    ) -> None:
        self.settings = settings
        self.store = store
        self._search = search
        self.execution: OperationExecution[
            CreateLinearIssueRequest, Any, MadeT, CreateLinearIssueSuccess
        ] = OperationExecution(settings=settings, store=store, kind=creation)
        self.executions: ByKind[OperationExecution[Any, Any, Any, Any]] = ByKind(
            {creation.name: self.execution}
        )
        self.settlement = Settlements(
            store=store,
            settlements=ByKind(
                {creation.name: OperationSettlement(settings=settings, store=store, kind=creation)}
            ),
        )
        self.decisions = Decisions(
            store=store,
            decisions=ByKind(
                {
                    creation.name: OperatorDecisions(
                        settings=settings, store=store, execution=self.execution, queue=queue
                    )
                }
            ),
        )
        self.runs = Runs(store)
        self.proposals = ProposalIntake(
            settings=settings, store=store, execution=self.execution, runs=self.runs
        )
        self.policy = load_policy(settings.policy_file)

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

    def search_linear_issues(
        self,
        *,
        request: SearchLinearIssuesRequest,
        caller: CallerIdentity,
    ) -> SearchLinearIssuesResponse:
        """A read-only search of Linear, filed under the run, by the search `proxy.server` chose."""
        return self._search(request=request, caller=caller)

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
