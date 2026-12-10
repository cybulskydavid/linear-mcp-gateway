"""Bringing the state database to the schema this gateway knows, and checking that it is there.

Migrations are Alembic revisions under `proxy/migrations`. They run as a step of their own,
`python -m proxy.admin migrate`, before the new gateway starts. The gateway itself only checks
the revision: several replicas starting at once must not race to change the schema.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy import Connection, Engine, text

# Advisory lock keys, one per kind of work that must not run twice at once.
MIGRATION_LOCK = 0x5052_4F58_0001

# The tables the gateway only ever adds to.
AUDIT_TABLES = ("run_events", "past_proposals")

# What would let a role rewrite the trail: its own privileges, or being able to act as the owner of
# a table or of its schema, which covers a superuser.
_CAN_REWRITE_AUDIT = text(
    "SELECT current_user, coalesce(bool_or("
    "pg_has_role(c.relowner, 'MEMBER') OR pg_has_role(n.nspowner, 'MEMBER') "
    "OR has_table_privilege(c.oid, 'UPDATE, DELETE, TRUNCATE') "
    "OR has_any_column_privilege(c.oid, 'UPDATE')), false) "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.oid IN (SELECT to_regclass(name) FROM unnest(CAST(:tables AS text[])) AS name)"
)
# The audit tables whose guard (revisions 0004 and 0005) is missing or does not fire in every
# session, as after a restore that stopped before it created the triggers: the revision alone would
# not say so. `A` is `ENABLE ALWAYS`.
_UNGUARDED_AUDIT = text(
    "SELECT name FROM unnest(CAST(:tables AS text[])) AS name WHERE NOT EXISTS ("
    "SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE t.tgrelid = to_regclass(name) AND t.tgname = name || '_append_only' "
    "AND p.proname = 'refuse_audit_change' AND t.tgenabled = 'A')"
)


class StateDatabaseNotReady(RuntimeError):
    """The database is not at the schema this gateway knows."""

    def __init__(self, current: str | None, expected: str, *, unknown: bool = False) -> None:
        if unknown:
            # All the gateway can establish is that this image does not hold the revision: a later
            # version's migration leaves one, and so do another branch and a hand-written one. It
            # cannot migrate from it either way, and the schema is never migrated down.
            message = (
                f"The state database is at revision {current}, which this gateway's image does "
                f"not hold; it needs revision {expected} and cannot migrate the database from "
                "there. If a later version of the gateway migrated it, run that version's image, "
                'or restore the backup taken before the upgrade ("Upgrades" in '
                "docs/operations.md). Otherwise find out where the revision came from before "
                "changing anything."
            )
        else:
            state = "has no schema" if current is None else f"is at revision {current}"
            message = (
                f"The state database {state}; this gateway needs revision {expected}. Run "
                "`python -m proxy.admin migrate` with this gateway's image first."
            )
        super().__init__(message)


class AuditNotAppendOnly(RuntimeError):
    """The audit trail could be changed or deleted: by the role the gateway signed in as, or by
    anyone the database no longer refuses."""

    @classmethod
    def by_role(cls, role: str) -> AuditNotAppendOnly:
        return cls(
            f"The database role {role} can change or delete the audit trail. Give the gateway a "
            "role of its own that owns nothing: run `python -m proxy.admin migrate` with "
            "MCP_MIGRATION_DATABASE_URL naming the schema's owner and MCP_DATABASE_URL that role."
        )

    @classmethod
    def unguarded(cls, tables: Sequence[str]) -> AuditNotAppendOnly:
        return cls(
            f"The trigger that keeps {' and '.join(tables)} append-only is missing, or does not "
            "fire always. If this database was restored, restore the backup again in full; "
            "otherwise the schema's owner sets it up again, with the statements under "
            '"Audit triggers" in docs/operations.md.'
        )


def _config() -> Config:
    """Where the revisions are, and nothing else.

    The database reaches Alembic as an open connection (`migrations/env.py`), never as a URL. A
    URL here would carry the password, and Alembic's configuration interpolates what it is given:
    the `%` of a percent-encoded password fails that, with the whole URL in the error.
    """
    config = Config()
    config.set_main_option("script_location", "proxy:migrations")
    return config


def head_revision() -> str:
    head = ScriptDirectory.from_config(_config()).get_current_head()
    assert head is not None, "proxy/migrations holds no revision"
    return head


def _unknown(revision: str | None) -> bool:
    """Whether the database names a revision this image does not hold."""
    if revision is None:
        return False
    known = ScriptDirectory.from_config(_config()).walk_revisions()
    return revision not in {script.revision for script in known}


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def require_current(engine: Engine) -> None:
    """Refuse a database that is not at this gateway's revision, older or newer."""
    current, expected = current_revision(engine), head_revision()
    if current != expected:
        raise StateDatabaseNotReady(current, expected, unknown=_unknown(current))


def require_append_only_audit(engine: Engine) -> None:
    """Refuse a database role that could rewrite the audit trail, and a database that would no
    longer refuse anyone else."""
    tables = {"tables": list(AUDIT_TABLES)}
    with engine.connect() as connection:
        role, can_rewrite = connection.execute(_CAN_REWRITE_AUDIT, tables).one()
        unguarded = connection.execute(_UNGUARDED_AUDIT, tables).scalars().all()
    if can_rewrite:
        raise AuditNotAppendOnly.by_role(role)
    if unguarded:
        raise AuditNotAppendOnly.unguarded(unguarded)


def _grant_gateway_privileges(connection: Connection, role: str) -> None:
    """The gateway's role reads and writes what it works on, and only adds to the audit trail.

    Applied after every migration, so a new table needs no grant of its own and a restored copy
    gets them back.
    """
    if connection.execute(text("SELECT current_user")).scalar_one() == role:
        raise RuntimeError(
            f"{role} migrates the schema, so it owns the audit trail; give the gateway another role"
        )
    found = connection.execute(
        text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": role}
    ).first()
    if found is None:
        raise RuntimeError(f"the database has no role {role}; create it, with LOGIN, first")

    schema = sql.Identifier(connection.execute(text("SELECT current_schema()")).scalar_one())
    tables = connection.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    ).scalars()
    grantee = sql.Identifier(role)
    statements = [
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, grantee),
        sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA {} TO {}").format(schema, grantee),
    ]
    for table in tables:
        if table == "alembic_version":
            privileges = "SELECT"
        elif table in AUDIT_TABLES:
            privileges = "SELECT, INSERT"
        else:
            privileges = "SELECT, INSERT, UPDATE, DELETE"
        name = sql.Identifier(table)
        statements += [
            sql.SQL("REVOKE ALL ON {} FROM {}").format(name, grantee),
            sql.SQL("GRANT {} ON {} TO {}").format(sql.SQL(privileges), name, grantee),
        ]
    # The driver quotes the names; SQLAlchemy would read a colon in one as a parameter.
    driver = connection.connection.driver_connection
    assert driver is not None, "a connection inside a transaction has its driver's"
    for statement in statements:
        driver.execute(statement)


def migrate(engine: Engine, revision: str = "head", *, gateway_role: str | None = None) -> None:
    """Bring the database to this gateway's revision, or to `revision`, which only tests name,
    and grant `gateway_role` what the gateway needs. Postgres changes its schema in a transaction,
    so every revision and grant commits together, or none does."""
    config = _config()
    with engine.begin() as connection:
        # Two migrations started together, by two deploy jobs for instance, run one after the other.
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK})
        current = MigrationContext.configure(connection).get_current_revision()
        if _unknown(current):
            raise StateDatabaseNotReady(current, head_revision(), unknown=True)
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
        if gateway_role is not None:
            _grant_gateway_privileges(connection, gateway_role)
