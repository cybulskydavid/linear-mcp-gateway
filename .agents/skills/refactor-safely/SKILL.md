---
name: refactor-safely
description: Use for any change of structure that must not change behaviour - a step of the target layout, a moved module, a split function, or clearing a file's exemptions.
---

# Refactor without changing behaviour

## The target layout

"Target layout, before 1.0.0" in `docs/architecture.md` gives the layout and the order of its
steps. Take the next step that has not landed, and only that step. If it cannot be done as written,
stop and say why; do not invent another layout. The layout is a person's decision.

Its rules:

- `core` knows no integration and no kind of operation: `grep -ri linear` over `core/` finds
  nothing.
- A slice under `operations/` is one kind of operation. Slices never import one another.
- `shared` imports nothing from the gateway and holds nothing with a business name.
- An operation's states, locks, idempotency and audit events stay in `core`. Slices call them and
  never copy them.

## What a refactor keeps

- Behaviour. Name a bug found on the way in the pull request, and fix it in a change of its own.
- Every test and its assertions. A test may move, change its imports or be renamed with the code.
  If one has to assert something else, the change is not a refactor.
- The meaning of stored data. Audit events keep their names: `tool.<tool name>.<event>`.
- Every exemption, and no new one.

## 1. Before

1. Run `uv run --frozen python dev/check.py` and note how many tests pass.
2. If modules move, change the import contracts in `pyproject.toml` first, to the layout you are
   heading for. Never add to `ignore_imports` to get there.

## 2. While

- Move files with `git mv`, in a commit of their own; change them in the next commit, so git
  pairs the two.
- Prove a mechanical step changes no code: compare `ast.dump(ast.parse(...))` of each file before
  and after, leaving out the imports for a move.
- Split a function first and move it after. Keep its signature and callers until the end.
- Keep each `# noqa: <rule> - <reason>` on the line it exempts, through moves and splits.
- Move a module's mypy overrides and `ignore_imports` entries in `pyproject.toml` with it.
- If a module or layer leaves a contract, name the contract that now covers its code.

## 3. After

- Remove each `# noqa` the change made unnecessary: Ruff reports one that suppresses nothing
  (`RUF100`). Remove the mypy overrides of modules that now pass.
- Run `dev/check.py` again: the same number of tests pass.
- Update "Where code goes" in `AGENTS.md`, the tables in `docs/architecture.md` and the paths in
  the skills, in both `.claude/skills/` and `.agents/skills/`.
- In the pull request, name the step, what moved where, each exemption that moved, and how you
  checked that nothing else changed.
