"""The runs an agent works through, each one started by the gateway.

A run groups one escalation's calls: the policy read, the searches, the proposal, and the audit
trail read back. The gateway hands its id out, so ids are unique and belong to one caller. An id
a caller made up could be reused by accident, and a request repeated under it later would be
answered with the issue an earlier escalation created.
"""

from __future__ import annotations

import uuid

from proxy.errors import RunNotFound
from proxy.identity.persons import CallerIdentity
from proxy.persistence import ProxyStore, StoreTransaction


class Runs:
    """Starting a run, and checking that a run id is one the gateway gave this caller."""

    def __init__(self, store: ProxyStore) -> None:
        self._store = store

    @staticmethod
    def start(caller: CallerIdentity, *, into: StoreTransaction) -> str:
        """A new run for this caller, recorded with whatever else the transaction writes."""
        run_id = f"run-{uuid.uuid4().hex}"
        into.start_run(caller_id=caller.user_id, run_id=run_id)
        return run_id

    def require(self, run_id: str, caller: CallerIdentity) -> None:
        """Refuse a run id the gateway did not start for this caller."""
        if not self._store.has_run(caller_id=caller.user_id, run_id=run_id):
            raise RunNotFound()
