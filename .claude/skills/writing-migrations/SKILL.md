---
name: writing-migrations
description: Writes and tests a database schema migration (Alembic or plain SQL) in a Python project - a table, column, index or constraint added, removed or altered, or stored rows backfilled or rewritten. Use for any change to what the database holds, before touching a migration file. Not for code that only reads or writes the existing tables (adding-behaviour).
---

# A schema migration

A database may be at any released revision and holds rows written by any earlier version, so a
migration is judged by what it does to those rows. Read the project's instructions first: they say
how revisions are written, run and released.

## Rules

- Never edit or remove a released revision: some database has already run it. Fix it with a new
  one.
- A revision imports no application code, so later code cannot change what it did.
- Leave transaction control to the migration runner, unless the database needs a statement run
  outside a transaction; then say what a failure halfway leaves behind.
- Stored rows keep their meaning. Fill a new column before making it required.
- Before repairing or converting values, establish which rows are affected and how the correct
  value follows from them. If the data and code do not establish it, ask. Fail on a value you
  cannot convert instead of guessing.
- Records meant only to grow, such as audit or history tables, keep what each row already says.
- Find out whether the old code keeps running during the upgrade. If it does, split the change:
  add, backfill, switch the code, remove later.
- Name the lock a statement takes on a large table, and batch long backfills.
- Write `downgrade()` as the project does, and say what going down loses.

## 1. Write it

Follow the newest revision's naming and header, and chain to the current head. The docstring says
why the schema changes and what happens to rows already stored.

## 2. Test it

On the real database engine: migrate to the revision before yours, insert rows as the earlier code
stored them (`NULL`s, the oldest shape, the longest value), migrate to head and assert what each
row holds. If the schema supplies a default, insert a row without the column.

## 3. Finish

Update the code that reads and writes the changed tables and the documents that describe them,
run the project's checks until they pass, and say what was not run.
