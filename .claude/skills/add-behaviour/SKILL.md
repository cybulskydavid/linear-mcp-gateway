---
name: add-behaviour
description: Add or change what the gateway does, such as a new MCP tool, a change to proposing, approving, executing or reconciling an operation, or a new operator action. Use before writing the code, to place each part in the right package and to know what the change must come with.
---

# Adding behaviour to the gateway

## First, stop if it touches the rules

Read the rules in `.github/copilot-instructions.md`. If the change adds a side effect in Linear,
loosens an approval, or lets anything authorize from what a client sends, stop and ask: those rules
are the product.

## Where each part goes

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

## An MCP tool

Follow `search_linear_issues` in `interfaces/mcp_layer.py`:

- `@mcp.tool` with `ToolAnnotations` that tell the truth, and a description that says what the
  tool does and does not do.
- Typed arguments with the constrained types of `models.py`, and the response model as the return
  type, so the tool advertises an output schema.
- The body inside `_operation_errors(ToolError)`, so errors are controlled and echo nothing.
- The service is synchronous: call it with `anyio.to_thread.run_sync(..., limiter=adapter_limiter)`
  when it can reach Linear.

## Tests

- Drive the gateway as a client does: the `client` fixture and `call_tool`, `propose` or `decide`
  from `tests/support/gateway_helpers.py`. Linear is the fake in `tests/support/`.
- Cover the refusals as well as the success: invalid input, a missing or wrong caller, Linear
  failing or unreachable, and a retry of the same call.
- Write each test's docstring as what it does and what it checks.
- A new tool belongs in the catalog checks of `tests/test_mcp_catalog.py`.

## Finish

- Update `docs/architecture.md` or `docs/operations.md` for what changed, and `README.md` if what
  it claims changed.
- Keep the pull request to about 500 changed lines of code, tests aside. Split it otherwise.
- Run `uv run --frozen python dev/check.py`.
