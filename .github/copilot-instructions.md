# Repository Instructions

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
- Keep the packages' direction: `interfaces` above `governance`, and `governance` above
  `identity`, `adapters`, `storage` and `observability`. The import contracts in `pyproject.toml`
  enforce it. Before 1.0.0 the code moves to the target layout in `docs/architecture.md`, a step
  at a time; do not add code that a later step would have to move.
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
