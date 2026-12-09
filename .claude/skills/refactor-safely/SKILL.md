---
name: refactor-safely
description: Restructure gateway code without changing what it does, such as a step of the move to the target layout (a generic core, a package per kind of operation, integrations apart), moving a module, splitting a large function, or clearing the lint and type exemptions of a file. Use for any change whose purpose is structure rather than behaviour.
---

# Refactoring without changing behaviour

## Where the code is going

`docs/architecture.md`, under "Target layout, before 1.0.0", gives the layout, the reasons for it
and the order of the steps. Take the next step that has not landed, and only that one. If a step
cannot be done as written, stop and say why rather than invent another layout. The layout is a
decision a person made, and changing it is theirs too.

The rules of the layout:

- `core` knows no integration and no kind of operation. `grep -ri linear` over `core/` finds
  nothing.
- A slice under `operations/` is one kind of operation. Slices do not import one another.
- `shared` imports nothing from the gateway, and holds nothing with a business name.
- The state of an operation, its locks, its idempotency and its audit events stay in the core.
  Slices call them and do not copy them.

## The rules

- A refactor changes no behaviour, and goes in a pull request of its own. If you find a bug on the
  way, name it and leave it for its own change.
- Tests keep their assertions. They may move, change their imports or be renamed with the code; if
  one has to assert something else, the change is not a refactor.
- Stored data does not change meaning. Audit events keep their names: `tool.<tool name>.<event>`
  gives the names stored today.
- One step, or one part of a step, per pull request: about 500 changed lines of code.

## Before

1. Run `uv run --frozen python dev/check.py` and note the number of tests that pass.
2. When modules move, change the import contracts in `pyproject.toml` first, to the layout you are
   heading for. Do not add to `ignore_imports` to get there.

## While

- For a purely mechanical step, such as a move, a rename or formatting, prove the code is the same:
  compare `ast.dump(ast.parse(...))` of each file before and after, leaving out the imports for a
  move. Commit such a step on its own, so its review is a glance.
- When splitting a function, keep its signature and its callers until the end: split, then move.
- Move files with `git mv`. A Ruff exemption is a `# noqa: <rule> - <reason>` on its line, so it
  moves with the code; keep it on the line it exempts when you split or reformat. Move a module's
  mypy overrides and its `ignore_imports` in `pyproject.toml` with it, and say in the pull request
  that each one moved and none was added. Move a file in one commit and change it in the next, so
  git pairs the two.
- When a module or a layer leaves a contract because its code moves elsewhere, say in the pull
  request which contract now covers that code.

## After

- When a split or a move fixes what a `# noqa` exempted, remove it: Ruff reports one that suppresses
  nothing (`RUF100`). Remove the mypy overrides of the modules you cleaned. Never add either.
- Run `dev/check.py` again: the same tests pass, and none was dropped.
- Update the tables in `docs/architecture.md` and `CLAUDE.md`, and the paths in the skills, for
  what moved.
- Say in the pull request which step it is, what moved where, and how you checked that nothing else
  changed.
