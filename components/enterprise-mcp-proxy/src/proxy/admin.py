"""Administer the gateway's state database: bring its schema up to date, check it, and make a
restored copy safe to run on.

It reads `MCP_DATABASE_URL`, the gateway's own role, and to migrate also
`MCP_MIGRATION_DATABASE_URL`, the role that owns the schema, and nothing else. Backups are the
database's own business, such as `pg_dump` or point-in-time recovery; this only does what the
gateway needs on top of them.

A restored database authorizes nothing. It does not know what was decided or executed after the
backup was taken, so an approval in it may already have created its issue. After a restore, and
before any gateway starts on it, `retire-open-proposals` sets aside every proposal and approval
that could still execute; what is still wanted is proposed and decided again.
"""

from __future__ import annotations

import argparse
import os
import sys

from sqlalchemy.exc import SQLAlchemyError

from proxy.persistence import (
    AuditNotAppendOnly,
    ProxyStore,
    StateDatabaseNotReady,
    database_engine,
    migrate,
    require_append_only_audit,
    require_current,
)


def _engine(variable: str = "MCP_DATABASE_URL"):
    url = os.getenv(variable, "").strip()
    if not url:
        raise SystemExit(f"Not done: set {variable} to the gateway's state database")
    try:
        return database_engine(url, pool_size=1)
    except (ValueError, SQLAlchemyError):
        raise SystemExit(f"Not done: {variable} must be a postgresql:// URL") from None


def _gateway_role() -> str:
    """The role `MCP_DATABASE_URL` signs in as, which `migrate` grants what the gateway needs."""
    engine = _engine()
    engine.dispose()
    role: str | None = engine.url.username
    if not role:
        raise SystemExit("Not done: MCP_DATABASE_URL must name the gateway's role")
    return role


def _migrate() -> str:
    role = _gateway_role()
    engine = _engine("MCP_MIGRATION_DATABASE_URL")
    try:
        migrate(engine, gateway_role=role)
    finally:
        engine.dispose()
    return "The state database is up to date."


def _check() -> str:
    engine = _engine()
    try:
        require_current(engine)
        require_append_only_audit(engine)
    finally:
        engine.dispose()
    return "The state database is up to date."


def _retire_open_proposals() -> str:
    store = ProxyStore(engine=_engine())
    try:
        with store.transaction() as transaction:
            retired = transaction.retire_open_proposals()
            left = transaction.count_claimable()
    finally:
        store.close()
    if left:
        raise RuntimeError(f"{left} approvals or proposals that could execute are still there")
    return (
        f"Set aside {retired} open proposals and approvals. Operations since the backup are not "
        "in it: check Linear before proposing again."
    )


_ACTIONS = {
    "migrate": (_migrate, "bring the schema up to date; run before a new version starts"),
    "check": (_check, "exit with an error unless the schema is the one this version needs"),
    "retire-open-proposals": (
        _retire_open_proposals,
        "after restoring a backup, set aside everything that could still execute",
    ),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    actions = parser.add_subparsers(dest="action", required=True)
    for name, (_, text) in _ACTIONS.items():
        actions.add_parser(name, help=text)
    args = parser.parse_args()
    try:
        print(_ACTIONS[args.action][0]())
    except (StateDatabaseNotReady, AuditNotAppendOnly) as error:
        print(f"Not ready: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except (RuntimeError, SQLAlchemyError) as error:
        # The driver's own message rather than SQLAlchemy's, which adds the statement. For a
        # connection that failed, it names the host and the user but never the password; for a
        # statement the database refused, it is the SQLSTATE and the objects the database named,
        # all the engine keeps of what the database said.
        detail = getattr(error, "orig", None) or error
        print(f"Not done: {type(detail).__name__}: {detail}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
