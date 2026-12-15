"""The state database: its connections, its reads, and the transactions that change it."""

from __future__ import annotations

import os
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

import psycopg
from sqlalchemy import Connection, Engine, create_engine, event, make_url, text
from sqlalchemy.engine import ExceptionContext

from proxy.persistence.records import (
    PAST_EXPIRY,
    PROPOSAL_BY_APPROVAL_ID,
    Attention,
    AttentionReason,
    AttentionWindow,
    IntegrationBackoff,
    StoredOperation,
    Unfinished,
)
from proxy.persistence.schema import require_append_only_audit, require_current
from proxy.persistence.transaction import StoreTransaction

# Every write transaction takes this lock first, so writes run one at a time across every replica.
# The gateway's guarantees rest on it: looking up a source case and binding it, or reading a
# proposal and claiming it, can never interleave with another writer. Writes are short and never
# wait on the network, so the cost is a queue of a few milliseconds.
WRITE_LOCK = 0x5052_4F58_0002
# Only one replica sweeps for notifications at a time, or each would post the same message.
NOTIFICATION_SWEEP_LOCK = 0x5052_4F58_0003
# Marks the delivery key of a notice about an operation of a kind the gateway does not carry out.
_OTHER_KIND_NOTICE = ":other_kind"

_UNFINISHED: dict[Unfinished, tuple[str, str]] = {
    "approved": ("approved_at", "state = 'approved' AND used_at IS NULL AND expires_at > now()"),
    "in_flight": ("COALESCE(used_at, created_at)", "state IN ('executing', 'unknown')"),
}


# How long an attempt to connect to the state database may take, unless its URL sets
# `connect_timeout` or the environment `PGCONNECT_TIMEOUT`, which psycopg reads as libpq does.
# psycopg would wait 130 seconds, while a request of a replica that cannot reach its database waits
# with it, and `check` or `migrate` seem to hang.
CONNECT_TIMEOUT_SECONDS = 10


def database_engine(url: str, *, pool_size: int = 10) -> Engine:
    """An engine for a `postgresql://` URL, or its `postgres://` spelling, through psycopg.

    The settings accept both, and a library that no longer knows the short name must not refuse
    a URL the configuration let through. An attempt to connect gives up after
    `CONNECT_TIMEOUT_SECONDS`, unless the URL or the environment sets its own. A statement's
    values are left out of the errors it raises, and so are the database's own words: both can
    hold what agents and operators wrote, and an error reaches the server's log and the span that
    recorded it.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() not in ("postgresql", "postgres"):
        raise ValueError("the state database must be PostgreSQL")
    if "connect_timeout" not in parsed.query and "PGCONNECT_TIMEOUT" not in os.environ:
        parsed = parsed.update_query_dict({"connect_timeout": str(CONNECT_TIMEOUT_SECONDS)})
    engine = create_engine(
        parsed.set(drivername="postgresql+psycopg"),
        pool_size=pool_size,
        pool_pre_ping=True,
        hide_parameters=True,
    )
    event.listen(engine, "handle_error", _withhold_what_the_database_said)
    return engine


def _withhold_what_the_database_said(context: ExceptionContext) -> None:
    """Replace the words of an error the database reported with its SQLSTATE and the names of the
    objects it was about.

    The database quotes what it was given: the whole row that broke a constraint, a value it could
    not read. Its words would reach the server's log and the span that recorded the error, outside
    the audit trail. The error keeps its type, and `diag` keeps everything the database reported,
    for code that has to tell one error from another. An error psycopg raises itself, such as a
    connection that failed, has no SQLSTATE and keeps its words: they name the host and the user,
    never the password, and `check` shows them to the operator.
    """
    error = context.original_exception
    if not isinstance(error, psycopg.Error) or error.sqlstate is None:
        return
    named = (
        ("table", error.diag.table_name),
        ("column", error.diag.column_name),
        ("constraint", error.diag.constraint_name),
    )
    parts = [f"SQLSTATE {error.sqlstate}"]
    parts += (f"{kind} {name}" for kind, name in named if name)
    said = ", ".join(parts)
    error.args = (said,)
    wrapper = context.sqlalchemy_exception
    if wrapper is not None:
        # SQLAlchemy copied the database's words into its own error before this hook ran.
        wrapper.args = (f"({type(error).__module__}.{type(error).__name__}) {said}",)


class AdvisoryLock:
    """A lock several replicas can try for, held on a connection of its own until released."""

    def __init__(self, engine: Engine, key: int) -> None:
        self._engine = engine
        self._key = key
        self._connection: Connection | None = None

    def acquire(self) -> bool:
        """Take the lock if nobody holds it; never waits."""
        connection = self._engine.connect()
        try:
            taken = connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": self._key}
            ).scalar_one()
            connection.commit()
        except BaseException:
            # The lock may be taken already, and it belongs to the session: a connection the pool
            # kept would hold it, as in `release`.
            connection.invalidate()
            connection.close()
            raise
        if not taken:
            connection.close()
            return False
        self._connection = connection
        return True

    def release(self) -> None:
        """Let go of the lock, and of the connection that held it.

        If the unlock fails, the connection is invalidated, which closes the physical connection:
        the lock belongs to the session, so a connection the pool kept would hold it for as long as
        it lived and no other replica could take it. The database frees a closed session's locks.
        """
        connection, self._connection = self._connection, None
        if connection is None:
            return
        try:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": self._key})
            connection.commit()
        except BaseException:
            connection.invalidate()
            raise
        finally:
            connection.close()


class ProxyStore:
    """Persistent state for approvals, idempotency, the audit trail and shared budgets.

    A pool of connections that every replica of the gateway shares through the database. Reads run
    on their own; writes go through `transaction`, one at a time across replicas.
    """

    def __init__(
        self,
        database_url: str | None = None,
        *,
        engine: Engine | None = None,
        pool_size: int = 10,
    ) -> None:
        if engine is None:
            if database_url is None:
                raise ValueError("a store needs a database URL or an engine")
            engine = database_engine(database_url, pool_size=pool_size)
        self._engine = engine
        self._pinned: ContextVar[Connection | None] = ContextVar("pinned", default=None)
        try:
            require_current(engine)
            require_append_only_audit(engine)
        except BaseException:
            engine.dispose()
            raise

    @property
    def engine(self) -> Engine:
        return self._engine

    def close(self) -> None:
        self._engine.dispose()

    @contextmanager
    def transaction(self) -> Iterator[StoreTransaction]:
        """Group state changes with their audit events: all of them commit, or none does."""
        with self._engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": WRITE_LOCK})
            transaction = StoreTransaction(connection)
            yield transaction
        # Reached only when the block raised nothing and the commit succeeded.
        transaction.committed()

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Make the reads inside see one moment, whoever writes meanwhile."""
        with self._engine.connect() as connection:
            connection = connection.execution_options(  # noqa: PLW2901 - the connection with its options replaces the plain one
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with connection.begin():
                token = self._pinned.set(connection)
                try:
                    yield
                finally:
                    self._pinned.reset(token)

    def lock(self, key: int) -> AdvisoryLock:
        return AdvisoryLock(self._engine, key)

    def _fetch(self, query: str, parameters: dict[str, Any] | None = None) -> list[Any]:
        pinned = self._pinned.get()
        if pinned is not None:
            return list(pinned.execute(text(query), parameters or {}).mappings())
        with self._engine.connect() as connection:
            return list(connection.execute(text(query), parameters or {}).mappings())

    def get_proposal(self, approval_request_id: str) -> StoredOperation | None:
        """The proposal under this approval id, also one that was set aside since."""
        rows = self._fetch(PROPOSAL_BY_APPROVAL_ID, {"approval_id": approval_request_id})
        return StoredOperation.from_row(rows[0]) if rows else None

    def get_operation(self, idempotency_key: str) -> StoredOperation | None:
        rows = self._fetch(
            f"SELECT *, {PAST_EXPIRY} FROM operations WHERE idempotency_key = :key",
            {"key": idempotency_key},
        )
        return StoredOperation.from_row(rows[0]) if rows else None

    def list_pending_proposals(
        self, *, limit: int, after: tuple[datetime, str] | None = None
    ) -> list[StoredOperation]:
        """Proposals still awaiting a decision, oldest first, at most `limit` of them.

        `after` continues past the proposal made at that time under that approval id, whether or
        not it is still waiting. An expired proposal authorizes nothing and cannot be decided, so it
        is not offered.
        """
        made, approval_id = after if after is not None else (None, "")
        rows = self._fetch(
            f"SELECT *, {PAST_EXPIRY} FROM operations "
            "WHERE state = 'pending_approval' AND expires_at > now() "
            "AND (CAST(:made AS timestamptz) IS NULL "
            "OR (created_at, approval_request_id) > (:made, :approval_id)) "
            "ORDER BY created_at, approval_request_id LIMIT :limit",
            {"made": made, "approval_id": approval_id, "limit": limit},
        )
        return [StoredOperation.from_row(row) for row in rows]

    def list_unfinished(
        self, which: Unfinished, *, limit: int, after: tuple[datetime, str] | None = None
    ) -> list[StoredOperation]:
        """Operations that were approved and have no result, oldest first, at most `limit`.

        Either those not carried out yet, by when they were approved, or those that hold a claim or
        ended in an unknown outcome, by when they were claimed. `after` continues past that time and
        approval id.
        """
        since, condition = _UNFINISHED[which]
        made, approval_id = after if after is not None else (None, "")
        rows = self._fetch(
            f"SELECT *, {PAST_EXPIRY} FROM operations "
            f"WHERE {condition} AND approval_request_id IS NOT NULL "
            "AND (CAST(:made AS timestamptz) IS NULL "
            f"OR ({since}, approval_request_id) > (:made, :approval_id)) "
            f"ORDER BY {since}, approval_request_id LIMIT :limit",
            {"made": made, "approval_id": approval_id, "limit": limit},
        )
        return [StoredOperation.from_row(row) for row in rows]

    def list_unexecuted_approvals(
        self,
        *,
        tool_name: str,
        limit: int,
        approved_before: datetime | None = None,
        after: tuple[datetime, str] | None = None,
    ) -> list[tuple[datetime, str]]:
        """The approvals of the operations stored under `tool_name` that nothing has claimed yet and
        that may still be carried out, each as when it was approved and its id, oldest first, at
        most `limit`. Only those given by `approved_before` when it is set. `after` continues past
        that time and approval id.

        Ids alone: each operation is read when its turn comes, so one that cannot be read stops only
        itself.
        """
        made, approval_id = after if after is not None else (None, "")
        rows = self._fetch(
            "SELECT approved_at, approval_request_id FROM operations "
            "WHERE state = 'approved' AND used_at IS NULL AND expires_at > now() "
            "AND tool_name = :tool "
            "AND (CAST(:before AS timestamptz) IS NULL OR approved_at <= :before) "
            "AND (CAST(:made AS timestamptz) IS NULL "
            "OR (approved_at, approval_request_id) > (:made, :approval_id)) "
            "ORDER BY approved_at, approval_request_id LIMIT :limit",
            {
                "tool": tool_name,
                "before": approved_before,
                "made": made,
                "approval_id": approval_id,
                "limit": limit,
            },
        )
        return [(row["approved_at"], row["approval_request_id"]) for row in rows]

    def last_unexecuted_approval(self, *, tool_name: str) -> datetime | None:
        """When the latest of the approvals `list_unexecuted_approvals` lists was given, or None
        for none. Whatever the clock of the replica that gave it said, it is among those listed up
        to this time."""
        rows = self._fetch(
            "SELECT max(approved_at) AS last FROM operations "
            "WHERE state = 'approved' AND used_at IS NULL AND expires_at > now() "
            "AND tool_name = :tool",
            {"tool": tool_name},
        )
        return rows[0]["last"]

    # -- Runs --------------------------------------------------------------------------------

    def has_run(self, *, caller_id: str, run_id: str) -> bool:
        """Whether the gateway started this run for this caller."""
        return bool(
            self._fetch(
                "SELECT 1 FROM runs WHERE caller_id = :caller AND run_id = :run",
                {"caller": caller_id, "run": run_id},
            )
        )

    # -- The audit trail ----------------------------------------------------------------------

    def list_events_for_run(
        self,
        run_id: str,
        caller_id: str | None = None,
        *,
        after: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The run's events in order, from the one after event id `after`.

        Only the ones `caller_id` caused when it is given, and at most `limit` when that is.
        """
        rows = self._fetch(
            "SELECT * FROM run_events WHERE run_id = :run_id AND id > :after "
            "AND (CAST(:caller_id AS text) IS NULL OR caller_id = :caller_id) "
            "ORDER BY id LIMIT :limit",
            {"run_id": run_id, "after": after, "caller_id": caller_id, "limit": limit},
        )
        return [dict(row) for row in rows]

    def measure_decisions(
        self,
        event_types: tuple[str, str, str, str, str, str],
        *,
        since: datetime,
    ) -> dict[str, Any]:
        """The numbers of a report on the proposals first made from `since` on, counted by the
        database in one statement, so from one moment: the keys are the fields of a
        `DecisionSummary`, without the window.

        The window has no end in the statement. What it counts is what the database holds when it
        runs, and an event dated later than the report's own clock, by a replica whose clock runs
        ahead, belongs to it as much as one dated earlier.

        `event_types` are the names of the events of a proposal, an approval, a rejection, a
        creation carried out, one reconciled, and a request that an operation already answered.
        A proposal is made again by a retry, and was made when it was first recorded, which may be
        before `since`. Its outcome is its last decision in the window, and the time to decide runs
        to its first.
        """
        proposed, approved, rejected, executed, reconciled, existing_case = event_types
        approval_id = "COALESCE(details->>'approval_request_id', '')"
        in_window = "created_at >= :since"
        rows = self._fetch(
            f"""
            WITH proposals AS (
                SELECT approval_id, made_at FROM (
                    SELECT DISTINCT ON (approval_id) approval_id, created_at AS made_at
                    FROM (
                        SELECT id, created_at, {approval_id} AS approval_id FROM run_events
                        WHERE event_type = :proposed
                    ) AS recorded
                    WHERE approval_id IN (
                        SELECT {approval_id} FROM run_events
                        WHERE event_type = :proposed AND created_at >= :since
                    )
                    ORDER BY approval_id, id
                ) AS first WHERE made_at >= :since
            ), decisions AS (
                SELECT {approval_id} AS approval_id,
                    (array_agg(event_type ORDER BY id DESC))[1] AS last_kind,
                    (array_agg(created_at ORDER BY id))[1] AS first_at
                FROM run_events
                WHERE event_type IN (:approved, :rejected) AND {in_window}
                GROUP BY 1
            ), carried_out AS (
                SELECT DISTINCT {approval_id} AS approval_id FROM run_events
                WHERE event_type IN (:executed, :reconciled) AND {in_window}
            ), measured AS (
                SELECT decisions.last_kind, carried_out.approval_id IS NOT NULL AS carried_out,
                    EXTRACT(EPOCH FROM (decisions.first_at - proposals.made_at))::float8 AS wait,
                    decisions.approval_id IS NULL AND EXISTS (
                        SELECT 1 FROM operations
                        WHERE approval_request_id = proposals.approval_id
                        AND state = 'pending_approval' AND expires_at > now()
                    ) AS open
                FROM proposals
                LEFT JOIN decisions USING (approval_id)
                LEFT JOIN carried_out USING (approval_id)
            )
            SELECT count(*) AS proposals,
                count(*) FILTER (WHERE last_kind = :approved) AS approved,
                count(*) FILTER (WHERE last_kind = :rejected) AS rejected,
                count(*) FILTER (WHERE open) AS open,
                count(*) FILTER (WHERE last_kind IS NULL AND NOT open) AS expired_undecided,
                count(*) FILTER (WHERE last_kind = :rejected)::float8
                    / NULLIF(count(last_kind), 0) AS rejection_rate,
                percentile_disc(0.5) WITHIN GROUP (ORDER BY wait) AS decision_seconds_median,
                percentile_disc(0.9) WITHIN GROUP (ORDER BY wait) AS decision_seconds_p90,
                (
                    SELECT count(*) FROM (
                        SELECT DISTINCT run_id, {approval_id} FROM run_events
                        WHERE event_type = :existing_case AND {in_window}
                    ) AS prevented
                ) AS duplicates_prevented,
                count(*) FILTER (WHERE carried_out) AS carried_out
            FROM measured
            """,
            {
                "proposed": proposed,
                "approved": approved,
                "rejected": rejected,
                "executed": executed,
                "reconciled": reconciled,
                "existing_case": existing_case,
                "since": since,
            },
        )
        return dict(rows[0])

    # -- Notifications ------------------------------------------------------------------------

    def list_needing_attention(
        self,
        window: AttentionWindow,
        *,
        limit: int,
        kinds: Collection[str],
        only: str | None = None,
    ) -> list[Attention]:
        """Operations waiting on an operator who has not been told yet, oldest first, as a gateway
        that carries out `kinds` tells them.

        - awaiting a decision: a proposal still open to one;
        - not executed: an approval given before the window's `unexecuted_before` that nothing
          has claimed;
        - needing reconciliation: an unknown outcome, or an execution claimed before the window's
          `stuck_before` and never finished, which only a stop in the middle of it leaves.

        An operation stops being due once a notification for it is recorded under its delivery key,
        and while one its receiver refused is postponed under it. The key is the reason, or for a
        kind not in `kinds` the reason marked as such: what such a gateway tells keeps neither a
        gateway that carries out the kind from telling its own, nor that one from telling it. With
        `only`, the one under that approval id. Expiry, and what was postponed until when, are
        judged by the database's clock, as everywhere.
        """
        rows = self._fetch(
            """
            SELECT approval_request_id, tool_name, served, caller_id, expires_at, past_expiry,
                reason, delivery_key FROM (
                SELECT approval_request_id, tool_name, caller_id, expires_at, created_at,
                    expires_at <= now() AS past_expiry, reason,
                    tool_name = ANY(CAST(:kinds AS text[])) AS served,
                    CASE WHEN tool_name = ANY(CAST(:kinds AS text[])) THEN reason
                        ELSE reason || :other_kind END AS delivery_key
                FROM (
                    SELECT *, 'awaiting_decision' AS reason FROM operations
                    WHERE state = 'pending_approval' AND expires_at > now()
                    UNION ALL
                    SELECT *, 'not_executed' AS reason FROM operations
                    WHERE state = 'approved' AND used_at IS NULL
                    AND approved_at <= :unexecuted_before
                    UNION ALL
                    SELECT *, 'needs_reconciliation' AS reason FROM operations
                    WHERE state = 'unknown' OR (state = 'executing' AND used_at <= :stuck_before)
                ) AS due
                WHERE approval_request_id IS NOT NULL
                AND (CAST(:only AS text) IS NULL OR approval_request_id = :only)
            ) AS keyed
            WHERE NOT EXISTS (
                SELECT 1 FROM notifications
                WHERE notifications.approval_request_id = keyed.approval_request_id
                AND notifications.reason = keyed.delivery_key
            ) AND NOT EXISTS (
                SELECT 1 FROM notification_attempts AS attempts
                WHERE attempts.approval_request_id = keyed.approval_request_id
                AND attempts.reason = keyed.delivery_key AND attempts.next_attempt_at > now()
            )
            ORDER BY created_at, approval_request_id LIMIT :limit
            """,
            {
                "unexecuted_before": window.unexecuted_before,
                "stuck_before": window.stuck_before,
                "limit": limit,
                "kinds": list(kinds),
                "other_kind": _OTHER_KIND_NOTICE,
                "only": only,
            },
        )
        return [
            Attention(
                approval_request_id=row["approval_request_id"],
                kind=row["tool_name"],
                served=bool(row["served"]),
                reason=AttentionReason(row["reason"]),
                delivery_key=row["delivery_key"],
                caller_id=row["caller_id"],
                expires_at=row["expires_at"],
                expired=bool(row["past_expiry"]),
            )
            for row in rows
        ]

    def record_notification(self, attention: Attention) -> None:
        """Note that the operator was told about this operation, under its delivery key."""
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO notifications (approval_request_id, reason, notified_at) "
                    "VALUES (:approval_id, :reason, now()) ON CONFLICT DO NOTHING"
                ),
                {"approval_id": attention.approval_request_id, "reason": attention.delivery_key},
            )

    def claimed_for_at_least(self, approval_request_id: str, wait: timedelta) -> bool:
        """Whether the operation was claimed at least `wait` ago, by the database's clock."""
        rows = self._fetch(
            "SELECT used_at <= now() - :wait AS long_enough FROM operations "
            "WHERE approval_request_id = :approval_id",
            {"approval_id": approval_request_id, "wait": wait},
        )
        return bool(rows and rows[0]["long_enough"])

    def postpone_notification(
        self, attention: Attention, *, first_wait: timedelta, longest: timedelta
    ) -> None:
        """Leave one notification for later, twice as long after each time it was refused, under
        its delivery key."""
        key = {"approval_id": attention.approval_request_id, "reason": attention.delivery_key}
        with self._engine.begin() as connection:
            failures = (
                connection.execute(
                    text(
                        "SELECT failures FROM notification_attempts "
                        "WHERE approval_request_id = :approval_id AND reason = :reason FOR UPDATE"
                    ),
                    key,
                ).scalar_one_or_none()
                or 0
            )
            # The exponent is bounded as well: a message refused for months must not overflow.
            wait = min(first_wait * 2 ** min(failures, 30), longest)
            connection.execute(
                text(
                    "INSERT INTO notification_attempts "
                    "(approval_request_id, reason, failures, next_attempt_at) "
                    "VALUES (:approval_id, :reason, :failures, now() + :wait) "
                    "ON CONFLICT (approval_request_id, reason) DO UPDATE SET "
                    "failures = excluded.failures, next_attempt_at = excluded.next_attempt_at"
                ),
                {**key, "failures": failures + 1, "wait": wait},
            )

    # -- Budgets every replica shares ---------------------------------------------------------

    def spend_tool_call(
        self, caller_id: str, *, capacity: float, per_second: float
    ) -> float | None:
        """Spend one call from the caller's token bucket; None if it could, else seconds to wait.

        One statement, so two replicas spending for one caller at once each see the other's spend.
        Time is the database's, as everywhere: a replica's clock may differ from another's, and a
        bucket one of them set back would give the next a refill that never happened. The bucket's
        time never goes back either: a transaction that began before another one's spend commits
        after it. Until the database's time reaches a bucket's, which a replica whose clock ran
        early may have left ahead of it, nothing refills it, and the wait includes that time.
        """
        refilled = (
            "LEAST(:capacity, budget.tokens + "
            "GREATEST(0, EXTRACT(EPOCH FROM (now() - budget.updated_at))) * :rate)"
        )
        parameters = {"caller": caller_id, "capacity": capacity, "rate": per_second}
        with self._engine.begin() as connection:
            spent = connection.execute(
                text(
                    "INSERT INTO tool_call_budgets AS budget (caller_id, tokens, updated_at) "
                    "VALUES (:caller, :capacity - 1, now()) "
                    f"ON CONFLICT (caller_id) DO UPDATE SET tokens = {refilled} - 1, "
                    "updated_at = GREATEST(budget.updated_at, now()) "
                    f"WHERE {refilled} >= 1 RETURNING tokens"
                ),
                parameters,
            ).one_or_none()
            if spent is not None:
                return None
            tokens, ahead = connection.execute(
                text(
                    f"SELECT {refilled}, "
                    "GREATEST(0, EXTRACT(EPOCH FROM (budget.updated_at - now())))::float8 "
                    "FROM tool_call_budgets AS budget WHERE caller_id = :caller"
                ),
                parameters,
            ).one()
        return ahead + max(0.0, (1.0 - tokens) / per_second)

    def backoff(self, integration: str) -> IntegrationBackoff:
        """What holds the integration back. One that has no row yet was never held."""
        rows = self._fetch(
            "SELECT refusal, retry_at, credential_refusals, "
            "COALESCE(retry_at > now(), false) AS held FROM integration_backoff "
            "WHERE integration = :integration",
            {"integration": integration},
        )
        if not rows:
            return IntegrationBackoff(
                refusal=None, retry_at=None, credential_refusals=0, held=False
            )
        return IntegrationBackoff(**rows[0])

    def hold(self, integration: str, refusal: str, *, seconds: float) -> None:
        """Nobody calls the integration for `seconds`, by the database's clock. Of two holds, the
        one that ends later stands. An integration held for the first time gets its row."""
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO integration_backoff (integration, refusal, retry_at) "
                    "VALUES (:integration, :refusal, now() + make_interval(secs => :seconds)) "
                    "ON CONFLICT (integration) DO UPDATE "
                    "SET refusal = EXCLUDED.refusal, retry_at = EXCLUDED.retry_at "
                    "WHERE integration_backoff.retry_at IS NULL "
                    "OR integration_backoff.retry_at <= now() "
                    "OR integration_backoff.retry_at < EXCLUDED.retry_at"
                ),
                {"refusal": refusal, "seconds": seconds, "integration": integration},
            )

    def hold_for_credential(
        self, integration: str, refusal: str, *, first_wait: float, longest: float
    ) -> int:
        """Count one more refusal of the credential and hold the integration, twice as long each
        time.

        A refusal that arrives while one is already held says nothing new and is not counted.
        Returns how many refusals there have been in a row. Time is the database's.
        """
        with self._engine.begin() as connection:
            # An integration refused for the first time gets its row, never held, to lock.
            connection.execute(
                text(
                    "INSERT INTO integration_backoff (integration) VALUES (:integration) "
                    "ON CONFLICT (integration) DO NOTHING"
                ),
                {"integration": integration},
            )
            held = (
                connection.execute(
                    text(
                        "SELECT refusal, retry_at, credential_refusals FROM integration_backoff "
                        "WHERE integration = :integration FOR UPDATE"
                    ),
                    {"integration": integration},
                )
                .mappings()
                .one()
            )
            now = connection.execute(text("SELECT now()")).scalar_one()
            refusals = held["credential_refusals"]
            if held["refusal"] == refusal and held["retry_at"] and held["retry_at"] > now:
                return refusals
            # The exponent is bounded as well: refused for weeks, it must not overflow.
            wait = min(first_wait * 2 ** min(refusals, 10), longest)
            until = now + timedelta(seconds=wait)
            later = held["retry_at"] is None or held["retry_at"] <= now
            later = later or held["retry_at"] < until
            connection.execute(
                text(
                    "UPDATE integration_backoff SET credential_refusals = :refusals"
                    + (", refusal = :refusal, retry_at = :until" if later else "")
                    + " WHERE integration = :integration"
                ),
                {
                    "refusals": refusals + 1,
                    "refusal": refusal,
                    "until": until,
                    "integration": integration,
                },
            )
        return refusals + 1

    def reset_credential_refusals(self, integration: str) -> None:
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE integration_backoff SET credential_refusals = 0 "
                    "WHERE integration = :integration AND credential_refusals <> 0"
                ),
                {"integration": integration},
            )

    def forget_credential_refusals(self, integration: str) -> None:
        """Lift a hold the gateway's credential caused, and start counting refusals afresh.

        For a gateway starting up: it may have been given a new credential, which nothing has
        refused yet. A rate limit's hold stands, since Linear set it.
        """
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE integration_backoff SET credential_refusals = 0, "
                    "refusal = CASE WHEN refusal = :refusal THEN NULL ELSE refusal END, "
                    "retry_at = CASE WHEN refusal = :refusal THEN NULL ELSE retry_at END "
                    "WHERE integration = :integration"
                ),
                {"refusal": "credential_refused", "integration": integration},
            )
