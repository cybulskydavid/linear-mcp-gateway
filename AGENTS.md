# Instructions for agents

These are the rules for the agents that change this repository: Claude Code, through `CLAUDE.md`,
and Codex. Follow the skill for the kind of change before writing it.

A governed MCP gateway in front of Linear: MCP hosts reach Linear only through the gateway, and
business mutations stay validated, approved out of band, and auditable.

Documentation: `README.md` (what it is, what is checked, how to deploy it), `docs/operations.md`
(deploying, configuring and running) and `docs/architecture.md` (boundaries, contracts, known
gaps). `dev/` holds the local development stack only; nothing in it is a deployment. Do not add
a document when one of these owns the topic, and keep `README.md` short. `docs/diagrams/` holds the
Mermaid sources `docs/architecture.md` links to; change them with the behaviour they show.

## Non-negotiable architecture rules

1. The agent never connects to Linear; remote business operations pass through the proxy.
2. The Linear credential is used by the proxy only, and never reaches a host, a model, or a log.
3. Every mutating tool validates its arguments server-side, whatever the client advertised.
4. High-risk operations require an independent human decision, made outside the agent's client.
5. Approval binds the exact request, expires, is single-use, and cannot be supplied by the caller.
6. Retries are idempotent; the proxy keeps no pending business state in process memory.
7. Important operations emit enough evidence to reconstruct the run.
8. Protocol affordances are not authorization boundaries. Elicitation, annotations, resource
   metadata, and catalog notifications describe or present; the proxy authorizes. Approval must
   never depend on a client-echoed field such as `request_state`.
9. Every tool advertises a meaningful output schema: return the response model, not an untyped
    mapping.
10. Target the `2026-07-28` protocol revision. Do not use or present features it removed, replaced,
    or deprecated, including Roots, Sampling, and Logging.

## Engineering rules

- Keep code explicit and simple; validate at boundaries; separate transport, business logic, and
  external integrations.
- Use typing and Pydantic models where they carry a contract.
- Return controlled, actionable errors that never echo submitted values.
- Add or update tests with behaviour changes, and write each test's docstring as what it does.
  Tests run against PostgreSQL; a fake Linear adapter lives in `tests/support/`, never in the
  package.
- Keep the packages' direction: `interfaces` above `core`, and `core` above
  `identity`, `integrations`, `persistence` and `observability`. The import contracts in `pyproject.toml`
  enforce it. Before 1.0.0 the code moves to the target layout in `docs/architecture.md`, a step
  at a time; until then, place code as "Where code goes" below says.
- Never let the gateway change or delete its audit trail: `run_events` and `past_proposals` only
  grow.
- Change the schema only with a new Alembic revision under `proxy/migrations`; never edit one
  that has been released.
- Never put secrets in source, prompts, fixtures, documentation, or logs.
- Keep repository documentation and user-facing output in English.
- Update `docs/operations.md` or `docs/architecture.md` when behaviour or architecture changes, and
  `README.md` when what it claims does.
- Distinguish protocol capabilities, protocol metadata, project decisions, and recommendations.
  Do not claim protocol, vendor, or compliance facts without verifying them.

## Skills

The same skills are in `.claude/skills/`, where Claude Code finds them, and in `.agents/skills/`,
where Codex does. Change both copies together: a test fails while they differ.

| Skill | When |
|---|---|
| `adding-behaviour` | before adding or changing what the gateway does |
| `writing-migrations` | for any change to the database schema or the rows it holds |
| `refactoring-safely` | for a change of structure, not behaviour |
| `reviewing-decisions` | to prepare a person's review: each decision, why this way, and the four Cartesian questions |

## Project specifics for the skills

The skills hold general rules for Python in vertical slices. These are this repository's:

- Calls to Linear run in a worker thread, under the adapter's concurrency limit.
- A new or changed tool changes the catalog tests: `tests/test_mcp_catalog.py` checks the schemas,
  and `tests/test_proxy_server.py` the exact list of tool names.
- A revision is written by hand beside the newest one (there is no `alembic.ini`), uses only `op`
  and SQL with bound parameters, and never commits. A revision on `origin/main` or an
  `origin/feat/X.Y.Z` branch is released. Replicas are stopped to upgrade, and operators roll back
  from a backup ("Upgrades" in `docs/operations.md`).
- The gateway signs in as a role of its own that `migrate` grants. A table the gateway only adds to
  is named in `AUDIT_TABLES` (`persistence/schema.py`), or the role can change it. The tests run the
  gateway as that role, and set up state as the owner.
- A trigger refuses any change to the rows of an audit table, from the owner too. A revision that
  fills a new column of one disables that trigger around the one statement, enables it again with
  `ENABLE ALWAYS TRIGGER`, and says why in its docstring. The trigger does not see `ALTER TABLE` or
  `DROP`: review a revision that alters an audit table as one that could rewrite it.
- A change that touches an AI Act obligation updates that table in `docs/architecture.md`. Pull
  requests fill in the template.

## Before you say a change works

Run `uv run --frozen python dev/check.py`. It runs the hooks and the whole test suite, as CI does.
On Windows, if importing SQLAlchemy fails with an application control error, add `--container`. Do
not try to get around the policy.

If the check was not run, or failed, say so.

## Where code goes

| Package, under `proxy/` | Holds | May import |
|---|---|---|
| `interfaces` | MCP, REST and operator pages: parsing, authentication, rendering | any package |
| `background` | loops that run beside requests | `operations`, `core`, `integrations`, `persistence`, `observability`, `shared` |
| `operations` | one package per thing an agent asks of an integration: a kind of operation the core carries out, or a search | `core`, `identity`, `integrations`, `persistence`, `observability`, `shared`; never one another |
| `core` | what may happen to an operation, and when, whatever its kind | `identity`, `persistence`, `observability`, `shared` |
| `identity` | who is calling | `observability`, `shared` |
| `integrations` | calls to other services, one package each: `linear` | `observability`, `shared` |
| `persistence`, `observability` | the database; traces and outbound calls | `shared` |
| `shared` | what has no business meaning, such as the rules for text taken in | nothing of the gateway |

The import contracts in `pyproject.toml` are the authority. They count indirect imports, except
"Background loops do not authenticate", which says why. Do not widen them or add to
`ignore_imports` to make an import work.

This table describes the code as it is. Before 1.0.0 it moves to the layout in
`docs/architecture.md`, under "Target layout, before 1.0.0": a generic `core`, one package per kind
of operation under `operations/`, the integrations under `integrations/`, and a `shared` package
that holds nothing with a business name. Until a step lands:

- Extend existing modules in their current packages. When a later layout step will move a module
  you changed, name that module in the pull request.
- Ask where to place a new module or package, or where existing code belongs if placement is unclear.
- Do not add a kind of operation that changes something outside the gateway before the generic
  `core` exists: copying an existing kind's lifecycle would duplicate the controls the core is
  there to hold once.


## How to write it

- Validate where data enters the gateway, once. A new rule needs a way it can go wrong that you can
  name, and a test of it.
- Whoever opens a connection, client, lock or task closes it, in `finally` or a context manager.
- Do not block the event loop: database and HTTP calls that are synchronous run in a worker thread.
- Bound everything that grows: pages, queues, caches, sessions, retries.
- A function that trips a complexity rule is split, not exempted. Older code that breaks a Ruff
  rule carries `# noqa: <rule> - <reason>` on that line, and older modules that break a mypy rule
  are listed with the error code in the mypy overrides of `pyproject.toml`. Both are debt: do not
  add to them. A line you change that carries one is a chance to fix it and remove the `# noqa`.
- Type what you write so that `mypy --strict` passes; `# type: ignore` needs the error code and a
  reason beside it.
- Do not loosen a check to get a change through: no new `# noqa`, `# type: ignore`, per-file ignore or
  mypy override, no rule taken out
  of `select`, no contract that refuses less, no change to `.pre-commit-config.yaml` or the
  workflows that checks less. If loosening is right, say so in the pull request, under "Does this
  loosen a check?", and why: a person decides. Ruff refuses a `# noqa` without a rule, and mypy a
  `# type: ignore` without a code; the reason is for review.
- CI refuses a change to, or the removal of, a migration revision the target branch already has.
- Write invisible and direction-changing characters as `\u` escapes, and read the diff before a
  commit.


## How to change it

- A refactor changes no behaviour, and goes in a pull request of its own.
- Keep a pull request small enough to review: about 500 changed lines of code, tests aside. Split a
  larger change, or say why it cannot be split.
- Do what was asked. Name other problems you find instead of fixing them on the way.
