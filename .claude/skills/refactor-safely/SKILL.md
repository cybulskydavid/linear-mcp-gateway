---
name: refactor-safely
description: Restructure gateway code without changing what it does, such as moving modules into vertical slices, splitting a large function, or clearing the lint and type exemptions of a file. Use for any change whose purpose is structure rather than behaviour.
---

# Refactoring without changing behaviour

## The rules

- A refactor changes no behaviour, and goes in a pull request of its own. If you find a bug on the
  way, name it and leave it for its own change.
- Tests keep their assertions. They may move or be renamed with the code; if one has to assert
  something else, the change is not a refactor.
- One slice or one package per pull request, about 500 changed lines of code.

## Before

1. Run `uv run --frozen python dev/check.py` and note the number of tests that pass.
2. When modules move, change the import contracts in `pyproject.toml` first, to the layout you are
   heading for. Do not add to `ignore_imports` to get there.

## While

- For a purely mechanical step, such as a move, a rename or formatting, prove the code is the same:
  compare `ast.dump(ast.parse(...))` of each file before and after, as the formatting commit of
  this repository did. Commit such a step on its own, so its review is a glance.
- When splitting a function, keep its signature and its callers until the end; split, then move.
- Keep the state of an operation, its locks and its idempotency in one shared place. Slices call
  them and do not copy them.

## After

- Remove the entries of the files you cleaned from `[tool.ruff.lint.per-file-ignores]` and the mypy
  overrides in `pyproject.toml`. Never add one.
- Run `dev/check.py` again: the same tests pass, and none was dropped.
- Say in the pull request what moved where, and how you checked that nothing else changed.
