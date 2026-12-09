---
name: new-migration
description: Use for any change to the database schema or to rows already stored - a table, column, index or constraint added, removed or altered.
---

# A new schema revision

There is no revision template and no `alembic.ini`, so `alembic revision` does not work here.
Write the file by hand.

## 1. Write it

1. Create it under `components/enterprise-mcp-proxy/src/proxy/migrations/versions/`, named with
   the next number and what it does, such as `0004_run_labels.py`. Set `revision = "0004"` and
   `down_revision` to the latest revision.
2. Copy the header of the latest revision: a docstring that says why the schema changes and what
   happens to rows stored before it, then `Revision ID`, `Revises` and `Create Date`, then the
   four typed module variables.
3. In `upgrade()`, use `op` and bound parameters. Fill a new column for the existing rows before
   making it `NOT NULL`, as `0003_case_issue_ids.py` does.
4. Never commit inside a revision: `proxy.storage.schema.migrate` runs every pending revision in
   one transaction, so a failure changes nothing.
5. Write `downgrade()` as the inverse. If going down loses data, say so in a comment.

Never change or remove a revision that is on `origin/main` or an `origin/feat/X.Y.Z` branch: a
database may already be at it. Fix it with a further revision. A Claude Code hook refuses the edit,
and CI refuses the pull request.

## 2. Test it

In `components/enterprise-mcp-proxy/tests/test_state.py`, follow
`test_operations_stored_before_issue_ids_were_keep_the_id_they_were_sent_with`:

1. `migrate(engine, "<the revision before yours>")` on `postgres.empty_database()`.
2. Insert rows with SQL as the earlier gateway stored them, edge cases included.
3. `migrate(engine)`, then assert what the rows hold.
4. Dispose of the engine in `finally`.

## 3. Finish

- Update the code under `proxy/storage/` that reads and writes the changed tables, and
  `records.py` if what is stored changes shape.
- Update `docs/architecture.md` if what the gateway stores changes, and `docs/operations.md` if
  an upgrade needs the operator to do something.
- Then follow "Before you say a change works" in `AGENTS.md`.
