# Linear MCP Gateway

A governance gateway for AI agents: an agent proposes, a person decides, and every step is kept as
evidence. It sits between MCP hosts, such as Claude Code, and the systems agents act on, of which
Linear is the first. It is written in Python with FastAPI, keeps its state in PostgreSQL, and
trusts your organization's OpenID Connect provider for both agents and operators.

It is meant to give deployers the means for part of their record-keeping and human-oversight
obligations under the EU AI Act, as [the architecture](docs/architecture.md#ai-act-what-the-gateway-supports)
sets out. It does not make a deployment compliant by itself. The database role the gateway runs
as can only add to the audit trail; whoever owns the database can still change it.

The interesting part is what happens when things go wrong: an approval given just before a restart,
an answer from Linear that never arrives, a backup restored over newer decisions. In each case the
gateway must not create an issue twice, or one that nobody approved.

## One operation, start to finish

```mermaid
sequenceDiagram
    participant A as Agent
    participant G as Gateway
    participant O as Operator
    participant L as Linear
    A->>G: create_linear_issue
    G-->>A: input_required (nothing created)
    O->>G: reads the exact text, approves it
    G->>G: commits the claim
    G->>L: creates the issue, once
    L--xG: the answer is lost
    G-->>O: unknown, not retried
    O->>G: reconcile
    G->>L: is there an issue with the id I gave it?
    L-->>G: OPS-1
    G-->>O: closed against OPS-1
```

1. **An agent proposes an issue,** with an OAuth access token from your realm. The gateway stores
   the proposal and calls nothing.
2. **An operator decides,** signed in to the gateway's pages in a browser the agent cannot reach,
   on the exact text.
3. **The gateway creates the issue** and records who proposed it, who approved it and why.
4. **If Linear's answer is lost, nobody guesses.** The operation is `unknown` and is not sent again
   until an operator has the gateway look for the issue it may have created.

[`test_operation_lifecycle.py`](components/enterprise-mcp-proxy/tests/test_operation_lifecycle.py)
follows this path over MCP and HTTP, and checks that Linear was sent exactly one creation.

## What has been checked, and how

| What | How |
|---|---|
| The whole path above, including the lost answer | automated tests: the real Linear adapter against a **simulated** Linear |
| Approval, retries, restarts, several replicas on one database, restore | automated tests against PostgreSQL 17, which CI runs on Linux |
| OAuth for MCP clients and operator sign-in | automated tests against a simulated realm; CI starts the development stack and signs an agent in with the MCP Python SDK's OAuth client, and an operator in through Keycloak 26.8, whose account is then refused as an agent's |
| The Docker image | CI builds it, checks it refuses an unmigrated database, migrates one, and checks its credentials and shutdown |
| A real Linear workspace | [`linear_check`](docs/operations.md#linear) against a sandbox team on 2026-12-06: Linear keeps the issue id the gateway gives it, and refuses a second creation with it; the dev stack proposed, approved and created issues there |
| Claude Code with OAuth; a real Slack, Mattermost or Google Chat channel | **not yet** |

## Deploy it

You need PostgreSQL with [two roles](docs/operations.md#the-state-database), an OpenID Connect realm such as Keycloak's, a Linear OAuth application, and
HTTPS in front of the gateway. Each release is published to GitHub Container Registry, with an
attestation of the workflow and commit that built it ([how to check
it](docs/operations.md#deploy-the-gateway)). Then, for each release:

```shell
# the release's image by its digest, once gh verified it as that release's (docs/operations.md)
image='ghcr.io/cybulskydavid/enterprise-mcp-proxy@sha256:<digest>'
# says whether the database needs migrating, or what else to fix first (docs/operations.md)
docker run --rm -e MCP_DATABASE_URL "$image" python -m proxy.admin check
# only if it needs migrating, with every replica of the earlier version stopped first: as the
# schema's owner, granting the gateway's role (MCP_DATABASE_URL)
docker run --rm -e MCP_MIGRATION_DATABASE_URL -e MCP_DATABASE_URL "$image" python -m proxy.admin migrate
# then start or replace the replicas from "$image", configured through the environment
```

[`docs/operations.md`](docs/operations.md) has the whole configuration, how to set up the realm and
the Linear application, and how to back up and restore the state.

To develop against a local stack (PostgreSQL, Keycloak and the gateway, with a sandbox Linear team),
see [Develop locally](docs/operations.md#develop-locally).

## Where to start reading

The code is in
[`components/enterprise-mcp-proxy/src/proxy`](components/enterprise-mcp-proxy/src/proxy).

| Question | Answer |
|---|---|
| What keeps one approval from creating two issues? | [`core/execution.py`](components/enterprise-mcp-proxy/src/proxy/core/execution.py), `run`: the claim is committed before Linear is called, whoever starts the execution, on whichever replica |
| Linear failed. May it be tried again? | the same file, `_create_issue_once`: only if Linear certainly acted on nothing |
| Why does a restored backup authorize nothing? | [`admin.py`](components/enterprise-mcp-proxy/src/proxy/admin.py), `retire-open-proposals`: it cannot know what was executed after it was taken |
| Can slow calls to Linear make an approval expire? | [`operator_web/actions.py`](components/enterprise-mcp-proxy/src/proxy/interfaces/operator_web/actions.py): the decision is recorded before anything waits for Linear |
| Who is the caller? | [`identity/persons.py`](components/enterprise-mcp-proxy/src/proxy/identity/persons.py): an issuer and a subject, because a subject alone can be somebody else in another realm |

## When to use it, and when not

Linear runs an [official MCP server](https://linear.app/docs/mcp) that acts as the connected user.
When one person works with an agent on their own account, that is the right choice, and this
gateway adds nothing.

The gateway is for an organization that wants agents to have less authority than an account: a few
tools, one team, creation only, a person's decision on each one, a Linear credential no host ever
sees, and an audit trail of its own.

**Its limits.** Agents name the incident they answer, and nothing checks that against the reporting
system. Writes to the state are serialized across replicas, which bounds throughput to what one
database lock allows. The full list is under [Known gaps](docs/architecture.md#known-gaps).

## Development

```shell
uv sync --locked
uv run --frozen python -m pre_commit install --hook-type pre-commit
uv run --frozen python dev/check.py
```

That runs the hooks and the tests, and needs Docker. Add `--container` to run the tests in Linux,
for a machine that cannot run them itself. It is a local convenience; CI is the check that counts.

Most changes are written by agents and reviewed by people. The agents work under
[`CLAUDE.md`](CLAUDE.md), which takes in the rules shared with every assistant
([`AGENTS.md`](AGENTS.md), which Codex reads too), with the skills in
`.claude/skills/` (and the same in `.agents/skills/` for Codex) and hooks that format and lint each file as it is written. A person reviews every
pull request, and the template asks whether it loosens a check; the `reviewing-decisions` skill
prepares that review and looks for loosened checks on purpose. CI refuses a change to a migration
revision the target branch already has.

The tests create a PostgreSQL database of their own each, on the server `MCP_TEST_DATABASE_URL`
names, or on the one of `dev/compose.tests.yaml`, which the command starts and which needs no
configuration. CI runs
the same checks on Linux, with the hooks of `pre-commit`. The suite drives a real gateway with a real MCP client. In VS Code, install the
recommended extensions and choose this repository's `.venv` as the interpreter.

## Next

- **More integrations, Sentry first,** each as new kinds of operation on the same core.
- **Operator roles per kind of operation, in 2.0.0.** Today one role decides everything.
- **Keep sensitive data out of the audit trail's readable text, in 2.0.0.** Today the trail
  keeps queries, proposals, justifications and operators' names as they were sent, and nothing may
  change it.
- **Record each execution's claim in the audit trail, in 2.0.0,** in the transaction that claims
  it. Today an operation that stops between its claim and its outcome shows `executing`, while its
  trail ends at `approved`.
- **Retry an unknown outcome safely.** A real team refused a second creation with an id it already
  held, which would let the gateway resend one instead of waiting for an operator. Its schema still
  does not promise it.
- **Take incidents from a trusted feed,** such as a Sentry webhook, in place of a case the agent
  names.

## Documentation

| File | Purpose |
|---|---|
| [`docs/operations.md`](docs/operations.md) | deploying and running the gateway: configuration, Linear, the identity provider, approval, notifications, the database |
| [`docs/architecture.md`](docs/architecture.md) | components, trust boundaries, approval and idempotency, known gaps |
| [`CHANGELOG.md`](CHANGELOG.md) | what each release changes for those who deploy it |
| [`AGENTS.md`](AGENTS.md) | rules for agents changing this repository |

MIT licensed, see [`LICENSE`](LICENSE).
