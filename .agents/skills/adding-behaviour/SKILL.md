---
name: adding-behaviour
description: Guides a change to what a Python application organised in vertical slices does - a new or changed use case, endpoint, tool, command or job - from where each part goes to the tests that prove it. Use before writing any change of behaviour, however small. Not for a change of structure alone (refactoring-safely) or of the database schema (writing-migrations).
---

# Add or change behaviour

A vertical slice is one use case and holds what changes with it, so one change stays in one place.
Read the project's instructions (`AGENTS.md`, `CLAUDE.md`) first: they name the packages, the
checks and what needs a person's approval, and they win over this page.

## 1. Stop and ask a person if the change

- weakens a security control, an approval or an audit record, or trusts something the caller says
  about its own permission;
- changes or deletes data that is meant to be kept;
- needs a rule or a value that neither the request nor the code gives;
- cannot be placed without breaking a dependency rule.

## 2. Place each part

- **The slice**: request and response types, the rules of this use case, its handler.
- **Core** (only what every slice must obey, such as a lifecycle or access control): names no
  slice. Slices call it and never copy it.
- **Integration**: calls to one external system, with its credential, timeouts and errors.
- **Persistence**: engine, transactions, queries over the schema.
- **Shared**: code with no business meaning, which imports nothing of the application.
- **Interface** (HTTP, CLI, tool, consumer): authenticate, parse, call the slice, render. No
  business rule.

Slices never import one another. A business rule two slices happen to share is copied, so each
can change alone; a rule they must never disagree on is an invariant and goes to the core. If an
import rule refuses an import, move the code, not the rule.

## 3. Write it

- Validate input once, where it enters, and return errors that do not echo it.
- Decide and write in one transaction. Keep network calls outside it.
- A repeated request does its work once, wherever a caller can retry.
- Record the change wherever the project records its other changes, in the same transaction.
- Do not block the event loop, and bound everything that can grow.

## 4. Test

Drive the slice as a caller does, with external systems faked. Each case is its own test: success
and what it records; each refusal; each failure of an external system; the same request retried.

## 5. Finish

Update the documents that describe what changed, run the project's checks until they pass, and say
what was not run.
