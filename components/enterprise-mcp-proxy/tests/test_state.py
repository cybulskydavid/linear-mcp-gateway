"""The state database: its schema, a restore from backup, and what replicas share through it."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event, make_url, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from proxy.core.rate_limit import ToolCallLimiter
from proxy.persistence import (
    NOTIFICATION_SWEEP_LOCK,
    AuditNotAppendOnly,
    ProxyStore,
    StateDatabaseNotReady,
    database_engine,
    migrate,
    require_append_only_audit,
)
from proxy.persistence.schema import current_revision, head_revision
from support import postgres
from support.gateway_helpers import (
    OPERATOR_ID,
    MockLinearAdapter,
    add_event,
    agent_client,
    approve_in_store,
    approve_without_executing,
    change_state,
    commit,
    create_issue,
    decide,
    gateway_app,
    gateway_settings,
    gateway_store,
    operator_approve,
    pass_time,
    propose,
    read_state,
    seconds_held,
    service_of,
    until_a_writer_waits,
    wait_for_state,
)


def _revision(url: str) -> str | None:
    engine = database_engine(url, pool_size=1)
    try:
        return current_revision(engine)
    finally:
        engine.dispose()


def _until_a_transaction_waits_for_a_row(store: ProxyStore) -> None:
    """Returns once a transaction on this database waits for another one to finish with a row."""
    deadline = time.monotonic() + 10
    with store.engine.connect() as connection:
        while time.monotonic() < deadline:
            waiting = connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
                )
            ).scalar_one()
            connection.rollback()
            if waiting:
                return
            time.sleep(0.02)
    raise AssertionError("no transaction waited for a row")


def _has_table(url: str, table: str) -> bool:
    engine = database_engine(url, pool_size=1)
    try:
        with engine.connect() as connection:
            found = connection.execute(text("SELECT to_regclass(:name)"), {"name": table})
            return found.scalar_one() is not None
    finally:
        engine.dispose()


def _migrate(url: str) -> None:
    engine = database_engine(url, pool_size=1)
    try:
        migrate(engine, gateway_role=postgres.GATEWAY_ROLE)
    finally:
        engine.dispose()


def test_a_database_without_the_schema_is_refused_until_it_is_migrated() -> None:
    """Opens a store on a database nobody has migrated, migrates it, then migrates it again.

    Checks the store refuses it and names the command that fixes it, opens once it is at the
    head revision, and that a second migration changes nothing.
    """
    url = postgres.empty_database()
    with pytest.raises(StateDatabaseNotReady, match=r"has no schema.*proxy.admin migrate"):
        ProxyStore(url)

    _migrate(url)
    ProxyStore(postgres.gateway_url(url)).close()
    head = _revision(url)
    _migrate(url)
    assert _revision(url) == head


def test_a_database_at_a_revision_this_image_does_not_hold_is_refused() -> None:
    """Migrates a database, then marks it as at a revision this image does not hold, as a later
    version leaves it, and so do another branch and a hand-written one, and opens a store on it
    and migrates it.

    Checks both refuse it, say only that the image does not hold the revision, and give the way
    back for the case a later version migrated it, rather than advise a migration that cannot go
    back; and that the migration leaves the database as it was.
    """
    url = postgres.empty_database()
    _migrate(url)
    engine = database_engine(url, pool_size=1)
    try:
        with engine.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num = 'f00dfeedbeef'"))
        unknown = (
            r"revision f00dfeedbeef, which this gateway's image does not hold.*"
            r"If a later version of the gateway migrated it.*restore the backup.*"
            r"Otherwise find out where the revision came from"
        )
        with pytest.raises(StateDatabaseNotReady, match=unknown):
            ProxyStore(postgres.gateway_url(url))
        with pytest.raises(StateDatabaseNotReady, match=unknown):
            migrate(engine, gateway_role=postgres.GATEWAY_ROLE)
    finally:
        engine.dispose()
    assert _revision(url) == "f00dfeedbeef"


@pytest.mark.named_runs
def test_a_postgres_url_the_settings_accept_is_one_the_gateway_runs_on(tmp_path: Path) -> None:
    """Configures the database as `postgres://`, the spelling the settings accept beside
    `postgresql://`, and runs a gateway and the migration on it.

    Checks the store opens it, and that a proposal is stored there, rather than refusing a URL
    the configuration let through.
    """
    url = postgres.empty_database()
    short = "postgres://" + url.split("://", 1)[1]
    _migrate(short)
    assert _revision(url) == head_revision()
    gateway = postgres.gateway_url(short)
    with agent_client(gateway_settings(tmp_path, database_url=gateway)) as client:
        approval_id = propose(client)
    assert _revision(short) == head_revision()
    store = ProxyStore(postgres.gateway_url(url))
    try:
        assert store.get_proposal(approval_id) is not None
    finally:
        store.close()


def test_a_gateway_does_not_start_on_a_database_that_is_not_ready(tmp_path: Path) -> None:
    """Builds the gateway over a database with no schema. Checks it refuses to start rather than
    create the schema itself: replicas starting together must not race to change it."""
    settings = gateway_settings(tmp_path, database_url=postgres.empty_database())
    with pytest.raises(StateDatabaseNotReady):
        gateway_app(settings)
    assert not _has_table(settings.database_url.get_secret_value(), "operations")


def test_a_database_from_a_later_gateway_is_refused_untouched(tmp_path: Path) -> None:
    """Opens a database whose revision this gateway does not know, as after rolling it back.

    Checks it is refused with both revisions named, and its revision is left as it was.
    """
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    engine = database_engine(postgres.owner_url(url), pool_size=1)
    head = head_revision()
    with engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'from-the-future'"))
    engine.dispose()

    with pytest.raises(StateDatabaseNotReady, match="from-the-future") as refused:
        ProxyStore(url)
    assert f"needs revision {head}" in str(refused.value)
    assert _revision(url) == "from-the-future"


def test_a_migration_that_fails_leaves_the_database_as_it_was() -> None:
    """Runs every revision and then fails before the migration commits, then migrates again.

    Checks no table and no revision of the failed one was kept, so the next migration runs from the
    beginning, and that it then succeeds.
    """
    url = postgres.empty_database()
    upgrade = command.upgrade

    def interrupted(config: object, revision: str) -> None:
        upgrade(config, revision)  # type: ignore[arg-type]
        raise RuntimeError("interrupted")

    with patch.object(command, "upgrade", interrupted), pytest.raises(RuntimeError):
        _migrate(url)
    assert _revision(url) is None and not _has_table(url, "operations")

    _migrate(url)
    assert _has_table(url, "operations")


def test_runs_that_left_a_trail_before_runs_were_recorded_stay_usable() -> None:
    """Migrates a database to the revision before runs were recorded, files events under two runs
    of one caller and under one of those ids for another caller, then migrates to the head.

    Checks each caller's runs are recorded as started when their first event was, and only for
    the caller who filed under them.
    """
    url = postgres.empty_database()
    engine = database_engine(url, pool_size=1)
    try:
        migrate(engine, "0001")
        filed = [
            ("agent", "run-a", "2026-01-01T10:00:00+00:00"),
            ("agent", "run-a", "2026-01-01T11:00:00+00:00"),
            ("agent", "run-b", "2026-01-02T10:00:00+00:00"),
            ("another-caller", "run-a", "2026-01-03T10:00:00+00:00"),
        ]
        with engine.begin() as connection:
            for caller_id, run_id, created_at in filed:
                connection.execute(
                    text(
                        "INSERT INTO run_events "
                        "(run_id, trace_id, caller_id, event_type, details, created_at) "
                        "VALUES (:run, 'trace', :caller, 'policy.read', '{}', :created_at)"
                    ),
                    {"run": run_id, "caller": caller_id, "created_at": created_at},
                )
        migrate(engine)

        with engine.connect() as connection:
            started = connection.execute(
                text("SELECT caller_id, run_id, started_at FROM runs ORDER BY caller_id, run_id")
            ).all()
    finally:
        engine.dispose()
    assert [(caller, run, when.isoformat()) for caller, run, when in started] == [
        filed[0],
        filed[2],
        filed[3],
    ]


def test_operations_stored_before_issue_ids_were_keep_the_id_they_were_sent_with() -> None:
    """Migrates a database to the revision before issue ids were stored, stores an operation whose
    outcome is unknown and a proposal set aside under the same key, then migrates to the head.

    Checks both have the id a gateway of that revision sent Linear, derived from their key, which
    is what reconciling the operation looks up.
    """
    url = postgres.empty_database()
    engine = database_engine(url, pool_size=1)
    try:
        migrate(engine, "0002")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO operations (idempotency_key, approval_request_id, caller_id, "
                    "request_hash, state, created_at) "
                    "VALUES ('operation-a', 'approval-a', 'agent', 'hash', 'unknown', now())"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO past_proposals (idempotency_key, approval_request_id, caller_id, "
                    "request_hash, state, created_at, replaced_at) VALUES ('operation-a', "
                    "'approval-before', 'agent', 'hash', 'pending_approval', now(), now())"
                )
            )
        migrate(engine)

        with engine.connect() as connection:
            ids = connection.execute(
                text(
                    "SELECT target_id FROM operations "
                    "UNION ALL SELECT target_id FROM past_proposals"
                )
            ).scalars()
            assert list(ids) == ["803bd912-57b4-4d4a-acb6-2843b01a0408"] * 2
    finally:
        engine.dispose()


def test_two_migrations_started_together_both_finish() -> None:
    """Migrates one empty database from two deploy jobs at once. Checks both succeed and the
    database ends at the head revision: the second waits for the first, then has nothing to do."""
    url = postgres.empty_database()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_migrate, [url, url]))
    engine = database_engine(url, pool_size=1)
    try:
        assert current_revision(engine) == head_revision()
    finally:
        engine.dispose()


def _admin(
    database_url: str | None, *arguments: str, owner: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs `python -m proxy.admin` as an operator would, with only the database in its
    environment: `database_url` as the gateway's, `owner` as the one that migrates."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MCP_", "LINEAR_", "OTEL_"))
    }
    if database_url is not None:
        environment["MCP_DATABASE_URL"] = database_url
    if owner is not None:
        environment["MCP_MIGRATION_DATABASE_URL"] = owner
    return subprocess.run(
        [sys.executable, "-m", "proxy.admin", *arguments],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_admin_command_migrates_and_checks_with_the_database_url_alone() -> None:
    """Checks, migrates and checks again an empty database through the command.

    Checks the first check fails and says what to run, and the rest succeed.
    """
    owner = postgres.empty_database()
    url = postgres.gateway_url(owner)

    before = _admin(url, "check")
    assert before.returncode == 1 and "proxy.admin migrate" in before.stderr
    for action in ("migrate", "check"):
        done = _admin(url, action, owner=owner)
        assert done.returncode == 0, done.stderr
        assert "up to date" in done.stdout


def test_a_password_a_url_has_to_encode_migrates_and_is_never_printed() -> None:
    """Migrates and checks, through the command, a database whose password has characters a URL
    percent-encodes, `%` among them.

    Checks both succeed and neither prints the password: Alembic is handed the connection, never
    the URL, so its configuration has no `%` of the password to take for its own syntax.
    """
    owner = postgres.database_with_password("never-printed@%:/#?")
    password = "never-printed-either%:/#?"
    role = postgres.role_with_password(password)
    url = make_url(owner).set(username=role, password=password).render_as_string(False)
    migrated = _admin(url, "migrate", owner=owner)
    checked = _admin(url, "check")

    assert migrated.returncode == 0 and checked.returncode == 0
    assert "up to date" in checked.stdout
    for run in (migrated, checked):
        assert "never-printed" not in run.stdout + run.stderr


def test_the_admin_command_refuses_without_saying_the_password() -> None:
    """Runs the command with no database, with a database that is not PostgreSQL, and with one it
    cannot reach. Checks each exits with an error that says why, and none prints the password."""
    missing = _admin(None, "check")
    assert missing.returncode == 1 and "set MCP_DATABASE_URL" in missing.stderr

    other = _admin("sqlite:///state.db", "check")
    assert other.returncode == 1 and "postgresql://" in other.stderr

    unreachable = _admin("postgresql://proxy:never-printed@127.0.0.1:1/proxy", "check")
    assert unreachable.returncode == 1 and "Not done" in unreachable.stderr
    assert "never-printed" not in unreachable.stderr + unreachable.stdout


@pytest.mark.named_runs
def test_a_restored_database_authorizes_nothing(tmp_path: Path) -> None:
    """Takes a backup while one issue is created, one approval waits to be carried out and one
    proposal waits for a decision. The gateway then carries out both, and the backup is restored
    and retired as the runbook says.

    Checks nothing is created a second time: the restored approval is not resumed and says why, the
    restored proposal can no longer be approved, and the issue created before the backup is still
    replayed to the agent.
    """
    settings = gateway_settings(tmp_path)
    with agent_client(settings) as client:
        done = propose(client, run_id="run-done")
        operator_approve(client, done)
        approved = propose(client, run_id="run-approved")
        pending = propose(client, run_id="run-pending")
        approve_without_executing(tmp_path, approved)
    backup = tmp_path / "backup"
    restored_url = postgres.copy_database(tmp_path, into=backup)
    with agent_client(settings) as client:
        wait_for_state(client, approved, "completed")
        operator_approve(client, pending)

    retired = _admin(restored_url, "retire-open-proposals")
    assert retired.returncode == 0, retired.stderr
    assert "Set aside 2" in retired.stdout
    with (
        patch.object(MockLinearAdapter, "create_issue") as create,
        agent_client(gateway_settings(backup)) as client,
    ):
        service = service_of(client)
        time.sleep(0.3)
        assert service.store.list_pending_proposals(limit=10) == []
        assert service.execution.resumable() == []
        refused = decide(client, pending, justification="Once more")
        status = service.decisions.approval_status(approved)
        replayed = create_issue(client, done, run_id="run-done")

    assert refused.status_code == 409
    assert status.status == "expired" and "restored from a backup" in status.message
    assert replayed["idempotent_replay"] is True
    create.assert_not_called()


@pytest.mark.named_runs
def test_retiring_says_so_when_something_could_still_execute(tmp_path: Path) -> None:
    """Retires a restored database with a trigger that quietly keeps operations from being deleted.

    Checks the command fails rather than report the database safe to run on.
    """
    settings = gateway_settings(tmp_path)
    with agent_client(settings) as client:
        propose(client)
    url = settings.database_url.get_secret_value()
    engine = database_engine(postgres.owner_url(url), pool_size=1)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION keep() RETURNS trigger LANGUAGE plpgsql "
                "AS 'BEGIN RETURN NULL; END'"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER keep BEFORE DELETE ON operations "
                "FOR EACH ROW EXECUTE FUNCTION keep()"
            )
        )
    engine.dispose()

    refused = _admin(url, "retire-open-proposals")
    assert refused.returncode == 1 and "could execute are still there" in refused.stderr


def test_writes_from_two_replicas_run_one_at_a_time(tmp_path: Path) -> None:
    """Holds a write transaction open on one store while a second store, as another replica would,
    starts its own.

    Checks the second waits until the first commits, so a lookup and the write that follows it
    never interleave with another replica's.
    """
    settings = gateway_settings(tmp_path)
    first, second = gateway_store(settings), gateway_store(settings)
    inside, release = threading.Event(), threading.Event()
    order: list[str] = []

    def hold() -> None:
        with first.transaction():
            inside.set()
            release.wait(5)
            order.append("first")

    def write() -> None:
        inside.wait(5)
        with second.transaction():
            order.append("second")

    threads = [threading.Thread(target=hold), threading.Thread(target=write)]
    for thread in threads:
        thread.start()
    inside.wait(5)
    time.sleep(0.2)
    assert order == []
    release.set()
    for thread in threads:
        thread.join(5)
    first.close()
    second.close()
    assert order == ["first", "second"]


@pytest.mark.named_runs
def test_an_operation_is_closed_only_once_it_was_claimed_for_the_wait_by_the_databases_clock(
    tmp_path: Path,
) -> None:
    """Claims an approved operation and tries to close it at once, then once it was claimed six
    minutes ago by the database's clock, with a wait of five.

    Checks the first is refused and leaves the operation executing, and the second closes it.
    """
    settings = gateway_settings(tmp_path)
    with agent_client(settings) as client:
        approval_id = propose(client)
    store = gateway_store(settings)
    try:
        approve_in_store(store, approval_id)
        proposal = store.get_proposal(approval_id)
        assert proposal is not None
        assert commit(
            store,
            "claim_execution",
            idempotency_key=proposal.idempotency_key,
            caller_id=proposal.caller_id,
            request_hash=proposal.request_hash,
            approval_request_id=approval_id,
        )
        closing = {
            "approval_request_id": approval_id,
            "approver_id": OPERATOR_ID,
            "justification": "Looked in every team, none",
            "claimed_for": timedelta(minutes=5),
        }
        assert commit(store, "close_operation", **closing) is False
        change_state(
            settings,
            "UPDATE operations SET used_at = now() - interval '6 minutes' "
            "WHERE approval_request_id = :approval_id",
            approval_id=approval_id,
        )
        assert commit(store, "close_operation", **closing) is True
    finally:
        store.close()


@pytest.mark.named_runs
@pytest.mark.parametrize("statement", ["approve_proposal", "reject_proposal", "claim_execution"])
def test_a_proposal_that_expires_while_waiting_for_another_replica_is_neither_decided_nor_claimed(
    tmp_path: Path, statement: str
) -> None:
    """Holds a write transaction open on one store, as another replica would, while a second store
    approves or rejects a proposal, or claims an approved one to carry it out, and has the proposal
    expire while the second waits for the first.

    Checks the decision or the claim is refused and the proposal stays as it was: its expiry is
    judged when the statement runs, after the wait, not when its transaction began.
    """
    settings = gateway_settings(tmp_path)
    with agent_client(settings) as client:
        approval_id = propose(client)
    holder, waiter = gateway_store(settings), gateway_store(settings)
    inside, release = threading.Event(), threading.Event()

    def hold() -> None:
        with holder.transaction():
            inside.set()
            release.wait(10)

    try:
        if statement == "claim_execution":
            approve_in_store(waiter, approval_id)
        proposal = waiter.get_proposal(approval_id)
        assert proposal is not None
        arguments = (
            {"idempotency_key": proposal.idempotency_key, "caller_id": proposal.caller_id}
            if statement == "claim_execution"
            else {"approver_id": OPERATOR_ID, "justification": "Reviewed it"}
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            held = pool.submit(hold)
            try:
                assert inside.wait(10)
                attempt = pool.submit(
                    commit,
                    waiter,
                    statement,
                    approval_request_id=approval_id,
                    request_hash=proposal.request_hash,
                    **arguments,
                )
                until_a_writer_waits(holder)
                change_state(
                    settings,
                    "UPDATE operations SET expires_at = clock_timestamp() "
                    "WHERE approval_request_id = :approval_id",
                    approval_id=approval_id,
                )
            finally:
                release.set()
            held.result(10)
            # A rejection answers with the state it refused the proposal from, None for none.
            assert attempt.result(10) is (None if statement == "reject_proposal" else False)
    finally:
        holder.close()
        waiter.close()
    assert read_state(
        settings,
        "SELECT state, used_at FROM operations WHERE approval_request_id = :approval_id",
        approval_id=approval_id,
    ) == [("approved" if statement == "claim_execution" else "pending_approval", None)]


def test_reads_in_a_snapshot_see_one_moment(tmp_path: Path) -> None:
    """Reads a run's trail inside a snapshot, has another replica record an event, and reads again.

    Checks the snapshot does not see the new event, and a read after it does.
    """
    settings = gateway_settings(tmp_path)
    reader, writer = gateway_store(settings), gateway_store(settings)
    add_event(writer, "run-snap", "event.0")
    with reader.snapshot():
        before = reader.list_events_for_run("run-snap")
        add_event(writer, "run-snap", "event.1")
        during = reader.list_events_for_run("run-snap")
    after = reader.list_events_for_run("run-snap")
    reader.close()
    writer.close()
    assert len(before) == len(during) == 1
    assert len(after) == 2


def test_one_replica_at_a_time_holds_the_notification_sweep(tmp_path: Path) -> None:
    """Has two replicas try for the sweep's lock. Checks the second is refused without waiting
    while the first holds it, and gets it once the first lets go."""
    settings = gateway_settings(tmp_path)
    one, other = gateway_store(settings), gateway_store(settings)
    held, wanted = one.lock(NOTIFICATION_SWEEP_LOCK), other.lock(NOTIFICATION_SWEEP_LOCK)
    try:
        assert held.acquire() is True
        assert wanted.acquire() is False
        held.release()
        assert wanted.acquire() is True
    finally:
        held.release()
        wanted.release()
        one.close()
        other.close()


def test_a_release_that_fails_does_not_keep_the_lock_on_a_pooled_connection(tmp_path: Path) -> None:
    """Has one replica's release of the sweep's lock fail on a connection that stays usable, then
    another replica try for the lock.

    Checks the failure reaches the caller and the physical connection is closed rather than
    returned to the pool with the session lock, so the other replica gets the lock.
    """
    settings = gateway_settings(tmp_path)
    one, other = gateway_store(settings), gateway_store(settings)
    held, wanted = one.lock(NOTIFICATION_SWEEP_LOCK), other.lock(NOTIFICATION_SWEEP_LOCK)

    def refuse_unlock(connection: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if "pg_advisory_unlock" in statement:
            raise RuntimeError("the unlock failed")

    try:
        assert held.acquire() is True
        event.listen(one.engine, "before_cursor_execute", refuse_unlock)
        with pytest.raises(RuntimeError, match="the unlock failed"):
            held.release()
        event.remove(one.engine, "before_cursor_execute", refuse_unlock)
        assert wanted.acquire() is True
    finally:
        wanted.release()
        one.close()
        other.close()


def test_an_acquire_that_fails_after_taking_the_lock_does_not_keep_it_on_a_pooled_connection(
    tmp_path: Path,
) -> None:
    """Has one replica's try for the sweep's lock fail at its commit, after the database granted
    the lock, on a connection that stays usable, then another replica try for the lock.

    Checks the failure reaches the caller and the physical connection is closed rather than
    returned to the pool with the session lock, so the other replica gets the lock.
    """
    settings = gateway_settings(tmp_path)
    one, other = gateway_store(settings), gateway_store(settings)
    failing, wanted = one.lock(NOTIFICATION_SWEEP_LOCK), other.lock(NOTIFICATION_SWEEP_LOCK)

    def refuse_commit(connection: Any) -> None:
        raise RuntimeError("the commit failed")

    try:
        event.listen(one.engine, "commit", refuse_commit)
        with pytest.raises(RuntimeError, match="the commit failed"):
            failing.acquire()
        event.remove(one.engine, "commit", refuse_commit)
        assert wanted.acquire() is True
    finally:
        wanted.release()
        one.close()
        other.close()


def test_a_spend_that_began_earlier_does_not_set_the_budgets_time_back(tmp_path: Path) -> None:
    """Has a spend of a caller's budget wait for the row another replica's transaction holds, and
    that transaction move the budget's time to a moment after the spend began.

    Checks the spend, once it goes through, leaves the budget's time where the other transaction
    put it: a bucket set back would have the next replica count a refill that never happened.
    """
    settings = gateway_settings(tmp_path)
    spender, holder = gateway_store(settings), gateway_store(settings)
    limiter = ToolCallLimiter(spender, per_minute=2)
    try:
        limiter.acquire("agent")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with holder.engine.begin() as connection:
                connection.execute(
                    text("SELECT 1 FROM tool_call_budgets WHERE caller_id = 'agent' FOR UPDATE")
                )
                spend = pool.submit(limiter.acquire, "agent")
                _until_a_transaction_waits_for_a_row(holder)
                later = connection.execute(
                    text(
                        "UPDATE tool_call_budgets SET updated_at = clock_timestamp() "
                        "WHERE caller_id = 'agent' RETURNING updated_at"
                    )
                ).scalar_one()
            spend.result(timeout=10)
        assert read_state(
            settings, "SELECT tokens, updated_at FROM tool_call_budgets WHERE caller_id = 'agent'"
        ) == [(0.0, later)]
    finally:
        spender.close()
        holder.close()


def test_a_hold_on_linear_is_shared_and_a_start_lifts_only_the_credentials(
    tmp_path: Path,
) -> None:
    """Has one replica hold Linear for a rate limit and another for a shorter one, then counts
    refusals of the credential, then starts a gateway.

    Checks every replica sees the longer hold; that a refusal during a hold is not counted again;
    and that a start lifts the credential's hold and count, while a rate limit Linear set stands.
    """
    settings = gateway_settings(tmp_path)
    one, other = gateway_store(settings), gateway_store(settings)
    one.hold("linear", "rate_limited", seconds=300)
    other.hold("linear", "rate_limited", seconds=5)
    held = other.backoff("linear")
    assert held.refusal == "rate_limited" and held.held
    assert 290 < seconds_held(settings, "linear") <= 300

    pass_time(settings, 301)
    waits = {"first_wait": 60.0, "longest": 900.0}
    assert one.hold_for_credential("linear", "credential_refused", **waits) == 1
    assert other.hold_for_credential("linear", "credential_refused", **waits) == 1
    held = one.backoff("linear")
    assert held.refusal == "credential_refused" and held.credential_refusals == 1
    assert 50 < seconds_held(settings, "linear") <= 60

    other.forget_credential_refusals("linear")
    held = one.backoff("linear")
    assert (held.refusal, held.retry_at, held.credential_refusals) == (None, None, 0)

    one.hold("linear", "rate_limited", seconds=90)
    other.forget_credential_refusals("linear")
    assert one.backoff("linear").refusal == "rate_limited"
    one.close()
    other.close()


def test_a_hold_on_linear_leaves_another_integration_s_alone(tmp_path: Path) -> None:
    """Stores another integration's hold, one that has ended, so any hold may replace it. Then has
    the gateway hold Linear, count and reset refusals of its credential, and forget them as a start
    does.

    Checks the other integration's hold is as it was stored.
    """
    settings = gateway_settings(tmp_path)
    until = datetime(2020, 1, 1, tzinfo=UTC)
    change_state(
        settings,
        "INSERT INTO integration_backoff (integration, refusal, retry_at, credential_refusals) "
        "VALUES ('another', 'credential_refused', :until, 4)",
        until=until,
    )
    store = gateway_store(settings)
    try:
        store.hold("linear", "rate_limited", seconds=30)
        change_state(
            settings,
            "UPDATE integration_backoff SET retry_at = retry_at - interval '31 seconds' "
            "WHERE integration = 'linear'",
        )
        store.hold_for_credential("linear", "credential_refused", first_wait=1.0, longest=2.0)
        store.reset_credential_refusals("linear")
        store.forget_credential_refusals("linear")
    finally:
        store.close()

    assert read_state(
        settings,
        "SELECT refusal, retry_at, credential_refusals FROM integration_backoff "
        "WHERE integration = 'another'",
    ) == [("credential_refused", until, 4)]


def test_an_integration_held_for_the_first_time_gets_a_hold_of_its_own(tmp_path: Path) -> None:
    """Reads the hold on an integration nothing has held, then holds it for a rate limit and again
    for a shorter one. Then counts a refusal of a third integration's credential, its first hold,
    and forgets the refusals as a start does.

    Checks the first integration reads as never held, then as held until the longer limit ends;
    that the third's first refusal is counted and holds it for the first wait until a start lifts
    it; and that Linear is held by none of it.
    """
    settings = gateway_settings(tmp_path)
    store = gateway_store(settings)
    try:
        never = store.backoff("tracker")
        assert (never.refusal, never.retry_at, never.credential_refusals) == (None, None, 0)
        store.hold("tracker", "rate_limited", seconds=30)
        store.hold("tracker", "rate_limited", seconds=5)
        assert store.backoff("tracker").refusal == "rate_limited"
        assert 25 < seconds_held(settings, "tracker") <= 30

        waits = {"first_wait": 60.0, "longest": 900.0}
        assert store.hold_for_credential("desk", "credential_refused", **waits) == 1
        held = store.backoff("desk")
        assert (held.refusal, held.credential_refusals) == ("credential_refused", 1)
        assert 55 < seconds_held(settings, "desk") <= 60
        store.forget_credential_refusals("desk")
        held = store.backoff("desk")
        assert (held.refusal, held.retry_at, held.credential_refusals) == (None, None, 0)

        linear = store.backoff("linear")
        assert (linear.refusal, linear.retry_at, linear.credential_refusals) == (None, None, 0)
    finally:
        store.close()


def test_two_replicas_holding_a_new_integration_at_once_leave_one_hold(tmp_path: Path) -> None:
    """Two replicas, each on connections of its own, hold integrations nothing has held at the same
    moment, ten rounds over: both for the same refusal of the credential, and both for a rate
    limit, one ending later than the other, in turn first.

    Checks each pair of credential refusals is counted once and holds the integration for the
    first wait, and each pair of rate limits leaves the one that ends later, whichever came first.
    """
    settings = gateway_settings(tmp_path)
    replicas = [gateway_store(settings), gateway_store(settings)]
    later, sooner = 30.0, 5.0
    try:
        for round_ in range(10):
            desk, tracker = f"desk-{round_}", f"tracker-{round_}"
            counted = _at_once(
                lambda store, desk=desk: store.hold_for_credential(
                    desk, "credential_refused", first_wait=60.0, longest=900.0
                ),
                replicas,
            )
            ends = (later, sooner) if round_ % 2 == 0 else (sooner, later)
            _at_once(
                lambda pair, tracker=tracker: pair[0].hold(
                    tracker, "rate_limited", seconds=pair[1]
                ),
                list(zip(replicas, ends, strict=True)),
            )

            assert counted == [1, 1]
            held = replicas[0].backoff(desk)
            assert (held.refusal, held.credential_refusals) == ("credential_refused", 1)
            assert 50 < seconds_held(settings, desk) <= 60
            assert 25 < seconds_held(settings, tracker) <= later
    finally:
        for store in replicas:
            store.close()


def _at_once(call: Callable[[Any], Any], arguments: list[Any]) -> list[Any]:
    """Calls `call` with each argument in a thread of its own, all released at the same moment,
    and returns what each returned, in order."""
    start = threading.Barrier(len(arguments))

    def run(argument: Any) -> Any:
        start.wait()
        return call(argument)

    with ThreadPoolExecutor(max_workers=len(arguments)) as pool:
        return list(pool.map(run, arguments))


def _stored_before_target_names(engine: Engine, until: datetime) -> None:
    """Migrates to the revision before the renames and stores, the way it did, an operation
    without naming its tool, a set-aside proposal, a source case and a hold on Linear."""
    migrate(engine, "0005")
    with engine.begin() as connection:
        for statement in (
            "INSERT INTO operations (idempotency_key, approval_request_id, caller_id, "
            "request_hash, state, created_at, linear_issue_id) VALUES ('operation-a', "
            "'approval-a', 'agent', 'hash', 'unknown', now(), 'issue-a')",
            "INSERT INTO past_proposals (idempotency_key, approval_request_id, caller_id, "
            "request_hash, state, created_at, replaced_at, linear_issue_id) VALUES "
            "('operation-a', 'approval-before', 'agent', 'hash', 'pending_approval', now(), "
            "now(), 'issue-a')",
            "INSERT INTO source_cases (caller_id, linear_team_id, source_system, "
            "source_case_id, idempotency_key, bound_at) VALUES ('agent', 'team-a', "
            "'pagerduty', 'case-a', 'operation-a', now())",
            "UPDATE linear_backoff SET refusal = 'rate_limited', retry_at = :until, "
            "credential_refusals = 3",
        ):
            connection.execute(text(statement), {"until": until})


def _downgrade(engine: Engine, revision: str) -> None:
    """Takes the schema down to `revision`, which the gateway itself never does."""
    config = Config()
    config.set_main_option("script_location", "proxy:migrations")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, revision)


def test_names_that_say_nothing_of_linear_keep_every_stored_value() -> None:
    """Migrates a database to the revision before the renames and stores, the way that revision
    did, an operation without naming its tool, a set-aside proposal, a source case and a hold on
    Linear. Then migrates to the head.

    Checks every value is under its new name, the tool the default gave the operation included;
    that the set-aside proposal is as it was; that the hold is Linear's; and that an operation
    stored without its tool is refused.
    """
    engine = database_engine(postgres.empty_database(), pool_size=1)
    until = datetime(2030, 1, 1, tzinfo=UTC)
    try:
        _stored_before_target_names(engine, until)
        set_aside = _rows(engine, "past_proposals")
        migrate(engine)

        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT tool_name, target_id FROM operations")
            ).all() == [("create_linear_issue", "issue-a")]
            assert connection.execute(
                text("SELECT target_scope, idempotency_key FROM source_cases")
            ).all() == [("team-a", "operation-a")]
            assert connection.execute(
                text(
                    "SELECT integration, refusal, retry_at, credential_refusals "
                    "FROM integration_backoff"
                )
            ).all() == [("linear", "rate_limited", until, 3)]
        assert _rows(engine, "past_proposals") == set_aside

        with pytest.raises(IntegrityError, match="tool_name"), engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO operations (idempotency_key, caller_id, request_hash, state, "
                    "created_at, target_id) VALUES ('operation-b', 'agent', 'hash', 'unknown', "
                    "now(), 'issue-b')"
                )
            )
    finally:
        engine.dispose()


def test_going_back_below_the_target_names_keeps_linear_s_values() -> None:
    """Stores rows before the renames, migrates to the head, adds a hold for another integration,
    then takes the schema back to the revision before and up again.

    Checks that below, every value is under its old name, the tool has its default again and
    Linear's hold is the one row; and that up again, the values are as they were at the head.
    The other integration's hold is lost going down, as the revision says.
    """
    engine = database_engine(postgres.empty_database(), pool_size=1)
    until = datetime(2030, 1, 1, tzinfo=UTC)
    try:
        _stored_before_target_names(engine, until)
        migrate(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO integration_backoff (integration, refusal) "
                    "VALUES ('another', 'rate_limited')"
                )
            )
        set_aside = _rows(engine, "past_proposals")

        _downgrade(engine, "0005")
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT tool_name, linear_issue_id FROM operations")
            ).all() == [("create_linear_issue", "issue-a")]
            assert connection.execute(text("SELECT linear_team_id FROM source_cases")).all() == [
                ("team-a",)
            ]
            assert connection.execute(
                text("SELECT id, refusal, retry_at, credential_refusals FROM linear_backoff")
            ).all() == [(1, "rate_limited", until, 3)]
            assert connection.execute(
                text(
                    "SELECT table_name, column_default FROM information_schema.columns "
                    "WHERE column_name = 'tool_name' ORDER BY table_name"
                )
            ).all() == [
                ("operations", "'create_linear_issue'::text"),
                ("past_proposals", "'create_linear_issue'::text"),
            ]
        assert _rows(engine, "past_proposals") == set_aside

        migrate(engine)
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT integration, refusal, retry_at, credential_refusals "
                    "FROM integration_backoff"
                )
            ).all() == [("linear", "rate_limited", until, 3)]
        assert _rows(engine, "past_proposals") == set_aside
    finally:
        engine.dispose()


def test_a_trail_is_read_through_its_index(tmp_path: Path) -> None:
    """Explains the query that reads one caller's trail for a run, with sequential scans off.

    Checks it uses the run and caller index: without it, reading a trail would scan every event the
    gateway has recorded.
    """
    store = gateway_store(gateway_settings(tmp_path))
    try:
        with store.engine.begin() as connection:
            connection.execute(text("SET LOCAL enable_seqscan = off"))
            plan = connection.execute(
                text(
                    "EXPLAIN SELECT * FROM run_events WHERE run_id = :run AND caller_id = :caller "
                    "ORDER BY id ASC"
                ),
                {"run": "run-1", "caller": "agent"},
            ).scalars()
            assert "run_events_by_run_and_caller" in " ".join(plan)
    finally:
        store.close()


@pytest.mark.parametrize("table", ["run_events", "past_proposals"])
@pytest.mark.parametrize(
    "statement", ["UPDATE {} SET caller_id = 'x'", "DELETE FROM {}", "TRUNCATE {}"]
)
def test_the_gateway_role_cannot_change_or_delete_the_audit_trail(
    tmp_path: Path, table: str, statement: str
) -> None:
    """Rewrites, deletes and empties each audit table as the role the gateway signs in as.

    Checks the database refuses each for want of the privilege, whatever the gateway's code does.
    """
    engine = database_engine(
        gateway_settings(tmp_path).database_url.get_secret_value(), pool_size=1
    )
    try:
        with pytest.raises(ProgrammingError) as refused, engine.begin() as connection:
            connection.execute(text(statement.format(table)))
        assert "permission denied" in postgres.said(refused.value)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "grant",
    [
        None,
        "GRANT UPDATE ON run_events TO {role}",
        "GRANT DELETE ON past_proposals TO {role}",
        "GRANT TRUNCATE ON run_events TO {role}",
        "GRANT UPDATE (details) ON run_events TO {role}",
        "GRANT {owner} TO {role}",
    ],
)
def test_a_gateway_does_not_start_as_a_role_that_could_rewrite_the_audit_trail(
    tmp_path: Path, grant: str | None
) -> None:
    """Starts a store as the schema's owner, or as the gateway's role after granting it one way to
    change the audit trail, membership of the owner included.

    Checks each is refused, and says what to run.
    """
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    owner = postgres.owner_url(url)
    if grant is None:
        url = owner
    else:
        statement = grant.format(role=postgres.GATEWAY_ROLE, owner=make_url(owner).username)
        engine = database_engine(owner, pool_size=1)
        with engine.begin() as connection:
            connection.execute(text(statement))
        engine.dispose()
    try:
        with pytest.raises(AuditNotAppendOnly, match="MCP_MIGRATION_DATABASE_URL"):
            ProxyStore(url)
    finally:
        if grant == "GRANT {owner} TO {role}":
            # Membership belongs to the server, so the session's role must lose it again.
            engine = database_engine(owner, pool_size=1)
            with engine.begin() as connection:
                connection.execute(
                    text(f"REVOKE {make_url(owner).username} FROM {postgres.GATEWAY_ROLE}")
                )
            engine.dispose()


def test_migrating_again_gives_the_gateway_role_back_its_grants(tmp_path: Path) -> None:
    """Takes every privilege on the proposals from the gateway's role, as a restore without them
    would, and migrates again. Checks the role can write them once more, and still not the trail."""
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    owner = database_engine(postgres.owner_url(url), pool_size=1)
    gateway = database_engine(url, pool_size=1)
    try:
        with owner.begin() as connection:
            connection.execute(text(f"REVOKE ALL ON operations FROM {postgres.GATEWAY_ROLE}"))
        migrate(owner, gateway_role=postgres.GATEWAY_ROLE)
        with gateway.begin() as connection:
            connection.execute(text("DELETE FROM operations"))
        require_append_only_audit(gateway)
    finally:
        owner.dispose()
        gateway.dispose()


def test_the_admin_command_migrates_only_for_a_role_of_its_own() -> None:
    """Migrates through the command without the owner's URL, with the owner as the gateway's role,
    and with a role that does not exist. Checks each is refused and says why, and that a refused
    migration keeps no schema."""
    owner = postgres.empty_database()

    without_owner = _admin(postgres.gateway_url(owner), "migrate")
    same_role = _admin(owner, "migrate", owner=owner)
    absent = make_url(owner).set(username="proxy_test_absent_role").render_as_string(False)
    unknown_role = _admin(absent, "migrate", owner=owner)

    assert "set MCP_MIGRATION_DATABASE_URL" in without_owner.stderr
    assert "give the gateway another role" in same_role.stderr
    assert "has no role proxy_test_absent_role" in unknown_role.stderr
    assert [run.returncode for run in (without_owner, same_role, unknown_role)] == [1, 1, 1]
    assert not _has_table(owner, "operations")


@pytest.mark.parametrize("table", ["run_events", "past_proposals"])
@pytest.mark.parametrize(
    "statement", ["UPDATE {} SET caller_id = 'x'", "DELETE FROM {}", "TRUNCATE {}"]
)
def test_the_audit_trail_refuses_changes_even_from_its_owner(
    tmp_path: Path, table: str, statement: str
) -> None:
    """Rewrites, deletes and empties each audit table as the schema's owner, who may do anything
    with it as far as privileges go. Checks the database refuses each as append-only."""
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    engine = database_engine(postgres.owner_url(url), pool_size=1)
    try:
        with pytest.raises(IntegrityError) as refused, engine.begin() as connection:
            connection.execute(text(statement.format(table)))
        assert "append-only" in postgres.said(refused.value)
    finally:
        engine.dispose()


@pytest.mark.parametrize("table", ["run_events", "past_proposals"])
@pytest.mark.parametrize(
    "statement", ["UPDATE {} SET caller_id = 'x'", "DELETE FROM {}", "TRUNCATE {}"]
)
def test_the_audit_trail_refuses_changes_in_replication_mode(
    tmp_path: Path, table: str, statement: str
) -> None:
    """Rewrites, deletes and empties each audit table in a session set to replication mode, where
    ordinary triggers do not fire. Checks the database refuses each as append-only."""
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    engine = database_engine(postgres.owner_url(url), pool_size=1)
    try:
        with pytest.raises(IntegrityError) as refused, engine.begin() as connection:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(text(statement.format(table)))
        assert "append-only" in postgres.said(refused.value)
    finally:
        engine.dispose()


def _rows(engine: Engine, table: str) -> list[tuple[object, ...]]:
    """Every value of every row, in the order of the columns, which a renamed column keeps."""
    with engine.connect() as connection:
        rows = connection.execute(text(f"SELECT * FROM {table} AS r ORDER BY r::text"))
        return [tuple(row) for row in rows]


def test_a_trail_stored_before_it_was_guarded_stays_and_is_guarded() -> None:
    """Migrates a database to the revision before the guard, stores a run event and a set-aside
    proposal, then migrates to the head. Checks every column of both is as it was, and that
    neither row can be deleted."""
    engine = database_engine(postgres.empty_database(), pool_size=1)
    try:
        migrate(engine, "0003")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO run_events (run_id, trace_id, caller_id, event_type, details, "
                    "created_at) VALUES ('run-a', 'trace', 'agent', 'policy.read', '{}', now())"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO past_proposals (idempotency_key, approval_request_id, caller_id, "
                    "request_hash, state, created_at, replaced_at, linear_issue_id) VALUES "
                    "('operation-a', 'approval-a', 'agent', 'hash', 'pending_approval', now(), "
                    "now(), 'issue-a')"
                )
            )
        stored = {table: _rows(engine, table) for table in ("run_events", "past_proposals")}
        migrate(engine)

        for table, before in stored.items():
            with pytest.raises(IntegrityError) as refused, engine.begin() as connection:
                connection.execute(text(f"DELETE FROM {table}"))
            assert "append-only" in postgres.said(refused.value), table
            assert len(before) == 1 and _rows(engine, table) == before, table
    finally:
        engine.dispose()


def _documented_trigger_repair() -> str:
    """The statements the operations document gives under "Audit triggers", as an operator runs
    them."""
    operations = Path(__file__).parents[3] / "docs" / "operations.md"
    section = operations.read_text(encoding="utf-8").split("**Audit triggers.**")[1]
    return section.split("```sql\n")[1].split("```")[0]


@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE run_events DISABLE TRIGGER run_events_append_only",
        "DROP TRIGGER past_proposals_append_only ON past_proposals",
        "ALTER TABLE run_events ENABLE REPLICA TRIGGER run_events_append_only",
        "ALTER TABLE run_events ENABLE TRIGGER run_events_append_only",
    ],
)
def test_a_database_whose_audit_guard_does_not_fire_is_refused(tmp_path: Path, damage: str) -> None:
    """Disables, drops, limits to replication or sets back to ordinary one of the audit triggers,
    as a restore that stopped part-way or a hand at the database would leave it, with the revision
    unchanged.

    Checks the gateway does not start and `check` fails, both naming the table, and that after the
    statements the operations document gives for it the gateway starts again and the table refuses
    a delete.
    """
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    engine = database_engine(postgres.owner_url(url), pool_size=1)
    with engine.begin() as connection:
        connection.execute(text(damage))
    engine.dispose()
    table = "past_proposals" if "past_proposals" in damage else "run_events"

    with pytest.raises(AuditNotAppendOnly, match=f"keeps {table} append-only"):
        ProxyStore(url)
    checked = _admin(url, "check")
    assert checked.returncode == 1 and "does not fire always" in checked.stderr

    engine = database_engine(postgres.owner_url(url), pool_size=1)
    try:
        with engine.begin() as connection:
            # No parameters, so the `%` of the function's message is not read as a placeholder.
            connection.execution_options(no_parameters=True).exec_driver_sql(
                _documented_trigger_repair()
            )
        ProxyStore(url).close()
        with pytest.raises(IntegrityError) as refused, engine.begin() as connection:
            connection.execute(text(f"DELETE FROM {table}"))
        assert "append-only" in postgres.said(refused.value)
    finally:
        engine.dispose()
