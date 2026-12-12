"""Alembic's entry point. The connection comes from `proxy.persistence.schema`, never from a URL.

A URL would carry the password through Alembic's configuration, which could print it in an error.
"""

from __future__ import annotations

from alembic import context

connection = context.config.attributes.get("connection")
if connection is None:
    raise RuntimeError(
        "Migrations run through `python -m proxy.admin migrate`, which hands them the connection"
    )
context.configure(connection=connection)
with context.begin_transaction():
    context.run_migrations()
