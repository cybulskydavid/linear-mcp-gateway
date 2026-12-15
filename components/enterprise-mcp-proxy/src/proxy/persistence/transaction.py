"""The statements that change an operation's state, inside one transaction.

Whether a proposal's time is up is judged by the database's clock, never by the replica's own: two
replicas whose clocks differ would otherwise disagree about one proposal.

A statement that decides a proposal, an operator's approval or rejection, or that claims an approval
to carry it out, judges the proposal's expiry when the statement runs, `statement_timestamp()`. A
transaction waits for the write lock after it begins, and `now()` is when it began: a proposal that
expired during the wait would still look open. Everything else a transaction decides about expiry
uses `now()`, one moment, so those decisions agree with each other; if they take a proposal for open
when it expired during the wait, the statement that decides it refuses it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb
from sqlalchemy import Connection, text

from proxy.persistence.records import (
    OPERATION_COLUMNS,
    PAST_EXPIRY,
    PROPOSAL_BY_APPROVAL_ID,
    OperationState,
    SourceCaseKey,
    StoredOperation,
)

# Everything that could still be approved or claimed, whatever the clock says.
_CLAIMABLE = (
    "FROM operations WHERE state IN ('pending_approval', 'approved') "
    "AND approval_request_id IS NOT NULL"
)


class StoreTransaction:
    """The statements that change state, run inside one transaction that `ProxyStore` opened.

    A state change and the audit event recording it go through the same transaction, so neither
    is ever committed without the other.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._after_commit: list[Callable[[], None]] = []

    def after_commit(self, action: Callable[[], None]) -> None:
        """Have `action` run once this transaction has committed, and never if it rolls back.

        For what tells the world about a change, such as a span: it must not report a change the
        database then threw away.
        """
        self._after_commit.append(action)

    def committed(self) -> None:
        """Run what waited for the commit; `ProxyStore` calls it once the commit has succeeded."""
        for action in self._after_commit:
            action()

    def _run(self, statement: str, parameters: dict[str, Any] | None = None):
        return self._connection.execute(text(statement), parameters or {})

    def reserve_proposal(  # noqa: PLR0913 - each column of a proposal is a keyword argument
        self,
        *,
        idempotency_key: str,
        approval_request_id: str,
        caller_id: str,
        request_hash: str,
        request_payload: dict[str, Any],
        lifetime: timedelta,
        tool_name: str,
        target_id: str,
    ) -> StoredOperation:
        """Store a proposal open for `lifetime` from now, or keep the one the key already holds."""
        # An expired proposal that never started executing authorizes nothing, so the same
        # caller and exact request, of the same kind, may replace it with a fresh one for the
        # operator to review. Without this the idempotency key would stay bound to a dead proposal
        # forever. What an operator read, and perhaps approved, stays readable under its own
        # approval id. Another kind's is kept, for the caller to be refused: what it means is that
        # kind's to say.
        now = datetime.now(UTC)
        self._set_aside(
            "FROM operations WHERE idempotency_key = :key AND caller_id = :caller "
            "AND request_hash = :hash AND tool_name = :tool "
            "AND state IN ('pending_approval', 'approved') AND expires_at <= now()",
            {"key": idempotency_key, "caller": caller_id, "hash": request_hash, "tool": tool_name},
        )
        self._run(
            "INSERT INTO operations (idempotency_key, approval_request_id, caller_id, tool_name, "
            "request_hash, request, expires_at, state, created_at, target_id) "
            "VALUES (:key, :approval_id, :caller, :tool, :hash, :request, now() + :lifetime, "
            "'pending_approval', :now, :target_id) ON CONFLICT (idempotency_key) DO NOTHING",
            {
                "key": idempotency_key,
                "tool": tool_name,
                "target_id": target_id,
                "approval_id": approval_request_id,
                "caller": caller_id,
                "hash": request_hash,
                "request": Jsonb(request_payload),
                "lifetime": lifetime,
                "now": now,
            },
        )
        row = (
            self._run(
                f"SELECT *, {PAST_EXPIRY} FROM operations WHERE idempotency_key = :key",
                {"key": idempotency_key},
            )
            .mappings()
            .one()
        )
        return StoredOperation.from_row(row)

    def retire_open_proposals(self) -> int:
        """Set aside every proposal and approval that could still execute, and say how many.

        For a restored database, which cannot know what was executed since the backup. They are
        moved to where nothing decides or executes from, rather than expired: an expiry is only
        compared with the clock, and a clock can be set back.
        """
        return self._set_aside(_CLAIMABLE, {})

    def retire_unclaimed(self, idempotency_key: str) -> None:
        """Set aside the proposal or approval under this key, if nothing has claimed it.

        For one whose source case another proposal takes over in this transaction: one that
        lapsed by this transaction's reading of the clock, which a replica whose transaction read
        an earlier moment could still find open, and approve or claim; or one that holds what a
        rule refuses now. Moved where nothing decides or executes from, it never is, whatever any
        clock says.
        """
        self._set_aside(f"{_CLAIMABLE} AND idempotency_key = :key", {"key": idempotency_key})

    def count_claimable(self) -> int:
        """How many operations could still be approved or claimed, whatever the clock says."""
        return self._run(f"SELECT COUNT(*) {_CLAIMABLE}").scalar_one()

    def _set_aside(self, selection: str, parameters: dict[str, Any]) -> int:
        """Move the selected operations to `past_proposals`; say how many left `operations`.

        One that never had an approval id was never shown to an operator, and is not kept.
        """
        self._run(
            f"INSERT INTO past_proposals ({OPERATION_COLUMNS}, replaced_at) "
            f"SELECT {OPERATION_COLUMNS}, :replaced_at {selection} "
            "AND approval_request_id IS NOT NULL",
            {**parameters, "replaced_at": datetime.now(UTC)},
        )
        return self._run(f"DELETE {selection}", parameters).rowcount

    def operation_for_source_case(self, case: SourceCaseKey) -> StoredOperation | None:
        """The operation the source case is bound to, or None if it is bound to none."""
        row = (
            self._run(
                f"SELECT operations.*, {PAST_EXPIRY} "
                "FROM source_cases JOIN operations USING (idempotency_key) "
                "WHERE source_cases.caller_id = :caller_id AND target_scope = :target_scope "
                "AND source_system = :system AND source_case_id = :case_id",
                case.as_parameters(),
            )
            .mappings()
            .one_or_none()
        )
        return StoredOperation.from_row(row) if row is not None else None

    def bind_source_case(self, case: SourceCaseKey, *, idempotency_key: str) -> None:
        """Bind the source case to an operation, replacing a binding the caller found free."""
        self._run(
            "INSERT INTO source_cases (caller_id, target_scope, source_system, source_case_id, "
            "idempotency_key, bound_at) "
            "VALUES (:caller_id, :target_scope, :system, :case_id, :key, :now) "
            "ON CONFLICT (caller_id, target_scope, source_system, source_case_id) "
            "DO UPDATE SET idempotency_key = excluded.idempotency_key, "
            "bound_at = excluded.bound_at",
            {**case.as_parameters(), "key": idempotency_key, "now": datetime.now(UTC)},
        )

    def approve_proposal(
        self,
        *,
        approval_request_id: str,
        request_hash: str,
        approver_id: str,
        justification: str,
    ) -> bool:
        result = self._run(
            "UPDATE operations SET approver_id = :approver, justification = :justification, "
            "approved_at = :now, state = 'approved' "
            "WHERE approval_request_id = :approval_id AND request_hash = :hash "
            "AND expires_at > statement_timestamp() AND state = 'pending_approval'",
            {
                "approver": approver_id,
                "justification": justification,
                "now": datetime.now(UTC),
                "approval_id": approval_request_id,
                "hash": request_hash,
            },
        )
        return result.rowcount == 1

    def reject_proposal(
        self,
        *,
        approval_request_id: str,
        request_hash: str,
        approver_id: str,
        justification: str,
    ) -> OperationState | None:
        """Refuse a proposal for good, and return the state it was refused from.

        Possible while nothing has started executing it: a pending proposal, or an approved one
        whose approval the operator withdraws. Execution claims an approved proposal with a
        conditional update of its own, so of a withdrawal and a claim exactly one succeeds.
        Returns None, and changes nothing, when the proposal can no longer be refused.
        """
        before = self._run(
            "SELECT state FROM operations WHERE approval_request_id = :approval_id FOR UPDATE",
            {"approval_id": approval_request_id},
        ).scalar_one_or_none()
        result = self._run(
            "UPDATE operations SET approver_id = :approver, justification = :justification, "
            "rejected_at = :now, state = 'rejected' "
            "WHERE approval_request_id = :approval_id AND request_hash = :hash "
            "AND expires_at > statement_timestamp() AND state IN ('pending_approval', 'approved') "
            "AND used_at IS NULL",
            {
                "approver": approver_id,
                "justification": justification,
                "now": datetime.now(UTC),
                "approval_id": approval_request_id,
                "hash": request_hash,
            },
        )
        return OperationState(before) if result.rowcount == 1 else None

    def claim_execution(
        self,
        *,
        idempotency_key: str,
        caller_id: str,
        request_hash: str,
        approval_request_id: str,
    ) -> bool:
        result = self._run(
            "UPDATE operations SET state = 'executing', used_at = statement_timestamp() "
            "WHERE idempotency_key = :key AND approval_request_id = :approval_id "
            "AND caller_id = :caller AND request_hash = :hash "
            "AND expires_at > statement_timestamp() AND state = 'approved'",
            {
                "key": idempotency_key,
                "approval_id": approval_request_id,
                "caller": caller_id,
                "hash": request_hash,
            },
        )
        return result.rowcount == 1

    def approval_stands(
        self,
        *,
        idempotency_key: str,
        caller_id: str,
        request_hash: str,
        approval_request_id: str,
    ) -> bool:
        """Whether the approval could still be claimed: the row `claim_execution` would update.

        Its expiry is judged when this statement runs, not when the transaction began: the
        transaction may have waited for another replica's write, and the approval expired then.
        """
        found = self._run(
            "SELECT 1 FROM operations "
            "WHERE idempotency_key = :key AND approval_request_id = :approval_id "
            "AND caller_id = :caller AND request_hash = :hash "
            "AND expires_at > statement_timestamp() AND state = 'approved'",
            {
                "key": idempotency_key,
                "approval_id": approval_request_id,
                "caller": caller_id,
                "hash": request_hash,
            },
        ).scalar_one_or_none()
        return found is not None

    def release_execution(self, idempotency_key: str) -> bool:
        """Undo a claim whose creation was certainly never acted on: approved again, unused."""
        result = self._run(
            "UPDATE operations SET state = 'approved', used_at = NULL "
            "WHERE idempotency_key = :key AND state = 'executing'",
            {"key": idempotency_key},
        )
        return result.rowcount == 1

    def mark_unknown(self, idempotency_key: str) -> bool:
        result = self._run(
            "UPDATE operations SET state = 'unknown' "
            "WHERE idempotency_key = :key AND state = 'executing'",
            {"key": idempotency_key},
        )
        return result.rowcount == 1

    def close_operation(
        self,
        *,
        approval_request_id: str,
        approver_id: str,
        justification: str,
        claimed_for: timedelta,
    ) -> bool:
        """End an operation whose outcome is unknown, claimed at least `claimed_for` ago by the
        database's clock: too long ago for an answer to come."""
        result = self._run(
            "UPDATE operations SET state = 'closed', approver_id = :approver, "
            "justification = :justification, rejected_at = :now "
            "WHERE approval_request_id = :approval_id AND state IN ('executing', 'unknown') "
            "AND used_at <= statement_timestamp() - :claimed_for",
            {
                "approver": approver_id,
                "justification": justification,
                "now": datetime.now(UTC),
                "approval_id": approval_request_id,
                "claimed_for": claimed_for,
            },
        )
        return result.rowcount == 1

    def get_proposal(self, approval_request_id: str) -> StoredOperation | None:
        """The proposal under this approval id as this transaction sees it, its own writes
        included."""
        row = (
            self._run(PROPOSAL_BY_APPROVAL_ID, {"approval_id": approval_request_id})
            .mappings()
            .first()
        )
        return StoredOperation.from_row(row) if row else None

    def state_of(self, idempotency_key: str) -> OperationState | None:
        """The operation's state as this transaction reads it, or None if there is none."""
        state = self._run(
            "SELECT state FROM operations WHERE idempotency_key = :key", {"key": idempotency_key}
        ).scalar_one_or_none()
        return OperationState(state) if state is not None else None

    def complete_operation(
        self,
        *,
        idempotency_key: str,
        response_payload: dict[str, Any],
    ) -> bool:
        result = self._run(
            "UPDATE operations SET state = 'completed', response = :response "
            "WHERE idempotency_key = :key AND state IN ('executing', 'unknown') "
            "AND approved_at IS NOT NULL",
            {"response": Jsonb(response_payload), "key": idempotency_key},
        )
        return result.rowcount == 1

    def start_run(self, *, caller_id: str, run_id: str) -> None:
        """Record a run the gateway has just handed out to this caller."""
        self._run(
            "INSERT INTO runs (caller_id, run_id, started_at) VALUES (:caller, :run, :now)",
            {"caller": caller_id, "run": run_id, "now": datetime.now(UTC)},
        )

    def append_event(
        self,
        *,
        run_id: str,
        trace_id: str,
        caller_id: str,
        event_type: str,
        details: dict[str, str],
    ) -> int:
        """Store one audit event and return its id, the cursor `GET /trace` pages by."""
        return self._run(
            "INSERT INTO run_events (run_id, trace_id, caller_id, event_type, details, created_at) "
            "VALUES (:run_id, :trace_id, :caller_id, :event_type, :details, :now) RETURNING id",
            {
                "run_id": run_id,
                "trace_id": trace_id,
                "caller_id": caller_id,
                "event_type": event_type,
                "details": Jsonb(details),
                "now": datetime.now(UTC),
            },
        ).scalar_one()
