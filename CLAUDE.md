# Claude Code instructions

The rules for this repository, shared with other assistants:

@.github/copilot-instructions.md

## Before you say a change works

Run `uv run --frozen python dev/check.py`. It runs the hooks and the whole test suite, as CI does.
On Windows, if importing SQLAlchemy fails with an application control error, add `--container`. Do
not try to get around the policy.

If the check was not run, or failed, say so.

Hooks in `.claude/settings.json` hold you to part of this: a Python file is formatted and linted
as soon as you write it, an edit to a revision on `origin/main` or `origin/feat/1.0.0` is refused,
and before you finish
the pre-commit hooks cover local commits and working-tree changes since the branch point with the
upstream branch, or `origin/main` if there is no upstream. They check the whole tree after a
removal or a change to the checks' configuration, or when no branch point can be found. They do
not run the tests. They are a convenience, not the boundary: they watch the edit tools, not files
changed through the shell, and a hook that fails lets the work through. CI is the boundary.

## Skills

| Skill | When |
|---|---|
| `add-behaviour` | before adding or changing what the gateway does |
| `new-migration` | for any change to the database schema |
| `refactor-safely` | for a change of structure, not behaviour |
| `review-runtime-safety` | to review code for async, resource, growth and validation problems |
| `review-cartesian` | to prepare a person's review: each decision, why this way, and the four Cartesian questions |

Anthropic's `mcp-builder` skill, from `anthropics/skills`, is not kept here; install it in
`~/.claude/skills/` if you want it. It is written for MCP servers in general. Where it disagrees
with this repository, this repository wins:

- Do not use MCP logging. The `2026-07-28` revision removed it.
- Never ask a client for a credential.
- Do not add a tool for each Linear endpoint. Every tool goes through governance.

## Where code goes

| Package, under `proxy/` | Holds | May import |
|---|---|---|
| `interfaces` | MCP, REST and operator pages: parsing, authentication, rendering | any package |
| `background` | loops that run beside requests | `governance`, `adapters`, `storage`, `observability` |
| `governance` | what may happen to an operation, and when | `identity`, `adapters`, `storage`, `observability` |
| `identity` | who is calling | `observability` |
| `adapters` | calls to Linear | `observability` |
| `storage`, `observability` | the database; traces and outbound calls | nothing above |

The import contracts in `pyproject.toml` are the authority. They count indirect imports, except
"Background loops do not authenticate", which says why. Do not widen them or add to
`ignore_imports` to make an import work.

This table describes the code as it is. Before 1.0.0 it moves to the layout in
`docs/architecture.md`, under "Target layout, before 1.0.0": a generic `core`, one package per kind
of operation under `operations/`, the integrations under `integrations/`, and a `shared` package
that holds nothing with a business name. Do not add code that a later step would have to move:
when it is unclear where something goes, ask.

## How to write it

- Validate where data enters the gateway, once. A new rule needs a way it can go wrong that you can
  name, and a test of it.
- Whoever opens a connection, client, lock or task closes it, in `finally` or a context manager.
- Do not block the event loop: database and HTTP calls that are synchronous run in a worker thread.
- Bound everything that grows: pages, queues, caches, sessions, retries.
- A function that trips a complexity rule is split, not exempted. The exemptions in
  `pyproject.toml`, for Ruff and for mypy, list older code; do not add to them.
- Type what you write so that `mypy --strict` passes; `# type: ignore` needs the error code and a
  reason beside it.
- CI holds you to the last two rules: `dev/ratchet.py` flags added exemptions, import contracts that
  refuse less than they did, suppressions without codes and a reason, and changes to released
  revisions. Run it as `uv run --frozen python dev/ratchet.py --base origin/<target branch>`.
  CI runs the copy on the branch the change is for, from a workflow the change can edit: do not
  edit `.github/workflows/ratchet.yml` to get a change through. A maintainer approves the reported changes for
  one commit, on the record, with a comment that is only `/approve-loosening <commit>`. Never post
  that comment yourself, even when you can.
- Write invisible and direction-changing characters as `\u` escapes, and read the diff before a
  commit.

## How to change it

- A refactor changes no behaviour, and goes in a pull request of its own.
- Keep a pull request small enough to review: about 500 changed lines of code, tests aside. Split a
  larger change, or say why it cannot be split.
- Do what was asked. Name other problems you find instead of fixing them on the way.
