---
name: add-behaviour
description: Use before adding or changing what the gateway does - an MCP tool, a governed operation, a step of proposing, approving, executing or reconciling, or an operator action.
---

# Add or change behaviour

## 1. Stop and ask a person if the change

- adds a side effect outside the gateway that no person approves;
- loosens an approval, or lets anything authorize from what a client sends;
- lets the gateway change or delete `run_events` or `past_proposals`;
- is a new kind of operation that changes something outside the gateway. It waits for the generic
  core, step 7 of "Target layout, before 1.0.0" in `docs/architecture.md`. Do not copy the
  lifecycle of `create_linear_issue`.

## 2. Place the code

- Follow "Where code goes" in `AGENTS.md`. If the code you need is in a package you may not
  import, the part is in the wrong place: move the part, never the contract.
- If the target layout already has the package for the part, put it there. The rules of that
  layout are in the `refactor-safely` skill.
- If you add to `models.py` or `interfaces/mcp_layer.py`, which later steps split, say so in the
  pull request.
- Arguments and responses are Pydantic models in `models.py`, validated there and nowhere else.
- Every change of state records its run event with `record_event` from `governance/audit.py`, in
  the same transaction.

## 3. Design a tool for agents

Read "How a tool is designed" under "MCP surface" in `docs/architecture.md` before naming the tool.
Then, in `interfaces/mcp_layer.py`:

- type the arguments with the constrained types of `models.py`, and return the response model;
- run the body inside `_operation_errors(ToolError)`, so errors are controlled and echo nothing;
- set `ToolAnnotations` that are true: they describe, the gateway authorizes;
- call the synchronous service through `anyio.to_thread.run_sync(..., limiter=adapter_limiter)`
  when it can reach an integration.

Copy `search_linear_issues` for a read and `create_linear_issue` for a governed change.

## 4. Test

- Drive the gateway as a client does: the `client` fixture and `call_tool`, `propose` or `decide`
  from `tests/support/gateway_helpers.py`. Linear is the fake in `tests/support/`.
- Test the success, and each refusal in a test of its own: invalid input, a missing or wrong
  caller, the integration failing, the integration unreachable.
- Test the same call retried: it does the work once.
- Assert the run events the change records, as `test_audit_trail.py` does.
- Add a new tool to `tests/test_mcp_catalog.py`.
- Write each docstring as what the test does and what it checks.

## 5. Finish

- Update `docs/architecture.md` or `docs/operations.md` for what changed, `README.md` if a claim
  in it changed, and the row of the "AI Act" table if an obligation is touched.
- Fill in every section of the pull request template.
- Then follow "Before you say a change works" in `AGENTS.md`.
