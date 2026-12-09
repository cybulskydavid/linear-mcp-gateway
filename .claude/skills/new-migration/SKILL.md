---
name: new-migration
description: Change the gateway's database schema with a new Alembic revision. Use whenever a change adds, removes or alters a table, column, index or constraint, or rewrites rows already stored.
---

# A new schema revision

There is no revision template and no `alembic.ini`: `alembic revision` does not work here. Write
the file by hand.

## Write it

1. Revisions are under `components/enterprise-mcp-proxy/src/proxy/migrations/versions/`. Name the
   new one with the next number and what it does, such as `0004_run_labels.py`, and set
   `revision = "0004"` and `down_revision` to the latest revision.
2. Copy the header of the latest revision: a docstring that says why the schema changes and what
   happens to rows stored before it, then `Revision ID`, `Revises` and `Create Date`, then the four
   typed module variables.
3. In `upgrade()`, use `op` and bound parameters. Fill a new column for the rows that exist before
   making it `NOT NULL`, as `0003_case_issue_ids.py` does. Do not commit inside a revision:
   `proxy.storage.schema.migrate` runs every pending revision in one transaction, so a failure
   changes nothing.
4. Write `downgrade()` as the inverse. Deployments do not migrate down, but tests can. If going
   down loses data, say so in a comment.
5. Never change a revision that is on `origin/main` or `origin/feat/1.0.0`: a database may already
   be at it. A hook refuses that edit, and CI refuses a change to a revision the target branch
   already has. Fix it with a further revision.

## Test it

In `components/enterprise-mcp-proxy/tests/test_state.py`, follow
`test_operations_stored_before_issue_ids_were_keep_the_id_they_were_sent_with`:

1. `migrate(engine, "<the revision before yours>")` on `postgres.empty_database()`.
2. Insert rows with SQL, the way the earlier gateway stored them, edge cases included.
3. `migrate(engine)`, then assert on what the rows hold now.
4. Dispose of the engine in `finally`.

## Finish

- Update the code that reads and writes the changed tables under `proxy/storage/`, and
  `records.py` if what is stored changes shape.
- Update `docs/architecture.md` when what the gateway stores changes, and `docs/operations.md`
  when an upgrade needs the operator to do something.
- Run `uv run --frozen python dev/check.py`; it migrates fresh databases in every test.
