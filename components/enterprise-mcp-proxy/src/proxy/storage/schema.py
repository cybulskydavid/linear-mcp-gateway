"""Bringing the state database to the schema this gateway knows, and checking that it is there.

Migrations are Alembic revisions under `proxy/migrations`. They run as a step of their own,
`python -m proxy.admin migrate`, before the new gateway starts. The gateway itself only checks
the revision: several replicas starting at once must not race to change the schema.
"""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

# Advisory lock keys, one per kind of work that must not run twice at once.
MIGRATION_LOCK = 0x5052_4F58_0001


class StateDatabaseNotReady(RuntimeError):
    """The database is not at the schema this gateway knows."""

    def __init__(self, current: str | None, expected: str) -> None:
        state = "has no schema" if current is None else f"is at revision {current}"
        super().__init__(
            f"The state database {state}; this gateway needs revision {expected}. Run "
            "`python -m proxy.admin migrate` with this gateway's image first."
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


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def require_current(engine: Engine) -> None:
    """Refuse a database that is not at this gateway's revision, older or newer."""
    current, expected = current_revision(engine), head_revision()
    if current != expected:
        raise StateDatabaseNotReady(current, expected)


def migrate(engine: Engine, revision: str = "head") -> None:
    """Bring the database to this gateway's revision, or to `revision`, which only tests name.
    Postgres changes its schema in a transaction, so every revision commits together, or none
    does."""
    config = _config()
    with engine.begin() as connection:
        # Two migrations started together, by two deploy jobs for instance, run one after the other.
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK})
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
