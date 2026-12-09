---
name: add-behaviour
description: Add or change what the gateway does, such as a new MCP tool, a new kind of governed operation, a change to proposing, approving, executing or reconciling an operation, or a new operator action. Use before writing the code, to place each part in the right package, to design the tool for agents, and to know what the change must come with.
---

# Adding behaviour to the gateway

## First, stop if it touches the rules

Read the rules in `.github/copilot-instructions.md`. If the change adds a side effect outside the
gateway, loosens an approval, lets anything authorize from what a client sends, or lets the
gateway change or delete its audit trail, stop and ask: those rules are the product. The gateway
is where an organisation shows it oversees its agents, and `docs/architecture.md`, under "AI Act",
says which obligations it gives the means for.

## Where the code is going

`docs/architecture.md`, under "Target layout, before 1.0.0", is where the code is headed: a
generic `core`, a package per kind of operation under `operations/`, integration clients under
`integrations/`, and technical `interfaces/`. Check which of its steps have landed.

- A new kind of operation that changes something outside the gateway waits for the generic core
  (step 7). Do not copy the lifecycle of `create_linear_issue` for it; say so and ask.
- Put a part where the target layout would, if that package exists already. Do not add to a
  module a later step splits up, such as `models.py` or `interfaces/mcp_layer.py`, without saying
  that you did and why.
- `shared` holds nothing with a business name. If the code names an operation, an approval, an
  issue or a case, it is the core's or a slice's.

## Where each part goes today

Under `components/enterprise-mcp-proxy/src/proxy/`:

| Part | Place |
|---|---|
| The contract: arguments and response | a Pydantic model in `models.py`, validated there and nowhere else |
| What may happen, and when | `governance/`, reached through `ProxyService` in `governance/service.py` |
| What is stored | `storage/`, written inside `store.transaction()`; a schema change needs the new-migration skill |
| A call to Linear | `adapters/`, behind `LinearAdapter` |
| The MCP tool, REST route or operator page | `interfaces/` |
| Evidence of what happened | `record_event` in `governance/audit.py`, in the same transaction |

The import contracts in `pyproject.toml` decide what may import what. If the code you need sits in
a package you may not import, the part is in the wrong place.

## Designing a tool for agents

A tool is read by a model that cannot ask what you meant. Design it for that reader, for many
replicas, and for a caller you do not trust:

- **One task per tool.** Its name says the action and its object, like `create_linear_issue`.
  Never one tool per endpoint of an integration: each tool is a governed operation with its own
  risk.
- **A description that says what the tool does, what it does not, and what happens next.** For
  a mutating tool, say that a person decides, and that its result may be a pending proposal.
- **Small, typed arguments.** Use the constrained types of `models.py`, with limits on every string
  and list. Free text is validated where it enters, once.
- **A response model as the return type,** so the tool advertises an output schema. Pages have a
  maximum, and nothing returns an unbounded list.
- **Errors the agent can act on,** through `_operation_errors(ToolError)`. They say what to do next
  and never quote what was submitted.
- **Annotations that tell the truth.** They describe; the gateway authorizes.
- **A retry of the same call is the same operation:** the operation's identity is derived from
  the request, never taken from the caller.
- **Synchronous work runs in a worker thread:** call the service with
  `anyio.to_thread.run_sync(..., limiter=adapter_limiter)` when it can reach an integration.

Follow `search_linear_issues` and `create_linear_issue` in `interfaces/mcp_layer.py`.

## Tests

- Drive the gateway as a client does: the `client` fixture and `call_tool`, `propose` or `decide`
  from `tests/support/gateway_helpers.py`. Linear is the fake in `tests/support/`.
- Cover the refusals as well as the success: invalid input, a missing or wrong caller, the
  integration failing or unreachable, and a retry of the same call.
- Check the evidence: the run events the change records, in `test_audit_trail.py`'s way.
- Write each test's docstring as what it does and what it checks.
- A new tool belongs in the catalog checks of `tests/test_mcp_catalog.py`.

## Finish

- Update `docs/architecture.md` or `docs/operations.md` for what changed, and `README.md` if what
  it claims changed. If the change bears on an obligation in the "AI Act" table, update that row.
- Keep the pull request to about 500 changed lines of code, tests aside. Split it otherwise.
- Fill in the pull request template, the alternatives you rejected included.
- Run `uv run --frozen python dev/check.py`, and `dev/ratchet.py` against the target branch.
