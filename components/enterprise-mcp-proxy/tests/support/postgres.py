"""A PostgreSQL database of its own for each test.

`MCP_TEST_DATABASE_URL` names a server and a database the tests may create databases from, such
as the `postgres` one. The schema is migrated once, into a template; each test that asks for a
database gets a copy of it, which is dropped when the test ends.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.pool import NullPool

from proxy.storage import database_engine, migrate

DEFAULT_SERVER = "postgresql://proxy:test@127.0.0.1:55432/postgres"
_TEMPLATE = f"proxy_test_template_{os.getpid()}"

_server: URL | None = None
_databases: dict[Path, str] = {}
_roles: list[str] = []


def _server_url() -> URL:
    global _server  # noqa: PLW0603 - one test server per session
    if _server is None:
        url = make_url(os.getenv("MCP_TEST_DATABASE_URL") or DEFAULT_SERVER)
        _server = url.set(drivername="postgresql+psycopg")
    return _server


def _admin() -> Engine:
    """Creating and dropping databases cannot happen inside a transaction."""
    return create_engine(_server_url(), isolation_level="AUTOCOMMIT", poolclass=NullPool)


def _url_of(name: str) -> str:
    return _server_url().set(database=name).render_as_string(hide_password=False)


def create_template() -> None:
    """Migrate a fresh template database, which every test's database is copied from."""
    admin = _admin()
    with admin.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{_TEMPLATE}" WITH (FORCE)'))
        connection.execute(text(f'CREATE DATABASE "{_TEMPLATE}"'))
    admin.dispose()
    engine = database_engine(_url_of(_TEMPLATE), pool_size=1)
    try:
        migrate(engine)
    finally:
        engine.dispose()


def drop_template() -> None:
    admin = _admin()
    with admin.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{_TEMPLATE}" WITH (FORCE)'))
    admin.dispose()


def empty_database() -> str:
    """A database with no schema at all, dropped with the test's others."""
    return _create('CREATE DATABASE "{}"', Path(f"/empty/{uuid.uuid4().hex}"))


def database_with_password(password: str) -> str:
    """An empty database owned by a role of its own that signs in with `password`, dropped with
    the test's other databases, and the role with it."""
    role = f"proxy_test_role_{uuid.uuid4().hex[:16]}"
    admin = _admin()
    with admin.connect() as connection:
        quoted = connection.execute(text("SELECT quote_literal(:p)"), {"p": password}).scalar_one()
        connection.execute(text(f'CREATE ROLE "{role}" LOGIN PASSWORD {quoted}'))
    admin.dispose()
    _roles.append(role)
    name = make_url(_create(f'CREATE DATABASE "{{}}" OWNER "{role}"', Path(f"/{role}"))).database
    return (
        _server_url()
        .set(database=name, username=role, password=password)
        .render_as_string(hide_password=False)
    )


def database_for(place: Path) -> str:
    """The URL of the database a test keeps its state in, created on first use.

    Keyed by the test's temporary directory, so everything a test builds from the same directory
    shares one state, as one deployment's replicas share theirs.
    """
    if place not in _databases:
        _create(f'CREATE DATABASE "{{}}" TEMPLATE "{_TEMPLATE}"', place)
    return _databases[place]


def copy_database(place: Path, *, into: Path) -> str:
    """Copy the database kept for `place` as it is now, as a backup taken this moment would hold it,
    and keep the copy for `into`. Whoever is connected to the original is disconnected first."""
    source = make_url(_databases[place]).database
    admin = _admin()
    with admin.connect() as connection:
        connection.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :name AND pid <> pg_backend_pid()"
            ),
            {"name": source},
        )
    admin.dispose()
    return _create(f'CREATE DATABASE "{{}}" TEMPLATE "{source}"', into)


def _create(statement: str, place: Path) -> str:
    name = f"proxy_test_{uuid.uuid4().hex[:16]}"
    admin = _admin()
    with admin.connect() as connection:
        connection.execute(text(statement.format(name)))
    admin.dispose()
    _databases[place] = _url_of(name)
    return _databases[place]


def drop_databases() -> None:
    """Drop every database and role created since the last call, whoever is still connected."""
    if not _databases and not _roles:
        return
    admin = _admin()
    with admin.connect() as connection:
        for url in _databases.values():
            name = make_url(url).database
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        for role in _roles:
            connection.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
    admin.dispose()
    _databases.clear()
    _roles.clear()
