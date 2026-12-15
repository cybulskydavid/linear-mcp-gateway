# Architecture

## Purpose

This document defines the components, their trust boundaries, the approval and idempotency
contracts, and what the system records about a run. Configuration and running are in
[`operations.md`](operations.md). [`README.md`](../README.md) says when the gateway is worth running
at all rather than Linear's official MCP server.

## Components

```text
        MCP host (e.g. Claude Code)          Operator's browser
                     |  OAuth access token          |  OIDC sign-in, session cookie
                HTTP | /mcp/                        | /operator
                     v                              v
        +-----------------------------------------------------+
        | Enterprise MCP Proxy, any number of replicas         |
        | policy / search / approval / audit trail            |
        +-----------+-----------------------------+-----------+
                    |                             |
                    v                             v
          +--------------------+        +--------------------+
          | Linear adapter     |        | PostgreSQL         |
          | GraphQL, one team  |        | all shared state   |
          +--------------------+        +--------------------+

        identity provider (e.g. Keycloak): access tokens for hosts, sign-in for operators

        proxy  --POST {"text": ...}-->  on-call webhook (Slack, Mattermost, Google Chat)
        what waits on an operator; never text the agent wrote
```

[`diagrams/gateway-components.mmd`](diagrams/gateway-components.mmd) shows the parts inside the
gateway as well.

The MCP host is the orchestrator. No project code sits between the model and the governance
boundary, so the controls hold for a general-purpose host that this project does not control.

The host never reaches Linear. The proxy owns the Linear credential, chooses the adapter, and
applies authentication, authorization, validation, approval, idempotency, and telemetry. A
replica keeps nothing that matters between requests: every replica reads and writes the same
PostgreSQL database, so any of them may answer any request.

### Where each operation lives

All of it is in `components/enterprise-mcp-proxy`, the code under `src/proxy` and the tests under
`tests`, with what they share in `tests/support`.

| Operation | Code | Tests |
|---|---|---|
| An agent proposes a creation | `core/proposals.py`: `create_linear_issue`, `_require_approval` | `test_proposals.py`, `test_source_cases.py` |
| An operator decides | `interfaces/operator_web/actions.py`, then `core/decisions.py`: `approve` and `reject`, both through `_decide` | `test_decisions.py`, `test_operator_sign_in.py` |
| The issue is created, tried again or reconciled | `core/execution.py`: `run`, `resume`; `core/settlement.py`: `reconcile`, `close` | `test_execution.py`, `test_approval_retry.py` |
| All three, with a lost answer | | `test_operation_lifecycle.py` |

**An operator approved, and the call to Linear failed. May it be tried again?** That is decided in
`core/execution.py`, in `_create_issue_once`, and nowhere else. It asks one question: is the failure an
`IntegrationUnavailable`? The kind of operation raises that, in
`operations/create_linear_issue/kind.py`, only for a `LinearUnavailable`, which the adapter raises
only when Linear certainly acted on nothing; which failures those are is `_NOT_SENT` in
`integrations/linear/linear.py`, plus a credential that could not be obtained. If so, the claim is
released and the approval is tried again. Anything else leaves the operation `unknown` for an
operator.

`core/operation.py` derives what identifies an operation from the request as its kind stores it,
`operations/create_linear_issue/kind.py` what that is for an issue and the id each source case's
issue is created under, `integrations/linear/operation_identity.py` how Linear knows it,
`persistence/transaction.py` holds every change of its state, and `core/audit.py` names and writes
the events.

The code is in packages, by what they are responsible for:

| Package | Responsibility |
|---|---|
| `interfaces/` | the boundaries: MCP (`mcp/`: `server.py` authenticates, meters and redacts every call and puts the surface together, `caller.py` who is calling, `errors.py` how a refusal becomes an MCP error, `pause.py` the pause before a creation, and one module for each tool, resource and prompt under `tools/`, `resources/` and `prompts/`), the agent's REST endpoints (`rest_api.py`), the bearer guard in front of both (`bearer.py`), how a refusal, or a request the routes cannot parse, becomes HTTP (`http_errors.py`), and the operator's pages (`operator_web/`: `session.py` who is asking, `views.py` what they see, `kinds/` what they show of each kind of operation, `actions.py` what they do) |
| `operations/` | one package for each thing an agent asks of an integration: `create_linear_issue/`, a kind of operation the core carries out, reaches Linear through its adapter and translates its errors into the core's; `search_linear_issues/` searches Linear and records the search, changing nothing, and keeps the hold Linear's refusals put on agents' calls to it, with the failures that say why nothing was searched (`errors.py`). Each holds what an agent asks of it and gets (`models.py`) |
| `core/` | the core, which speaks neither HTTP nor MCP: the parts an agent's requests reach, and its reads of the policy and the audit trail (`service.py`, which holds the parts `server.py` puts together), how a creation is proposed (`proposals.py`), decided (`decisions.py`), carried out (`execution.py`) and settled (`settlement.py`), what a kind of operation gives it (`kinds.py`, `integration_errors.py`), the hold an integration's refusal puts on agents' calls and approvals, which an operator's reconciliation and closing do not wait for (`integration_errors.py`), the runs it starts (`runs.py`), the policy, the rate limit, the pilot's measures and the audit events, and the failures its rules define (`errors.py`) |
| `identity/` | who is calling: how an agent's token is checked (`auth.py`), how the provider vouches for an operator (`oidc.py`), and how both are named (`persons.py`), and the failures of telling who is calling (`errors.py`) |
| `background/` | the gateway's own work: resuming approvals (`resumption.py`) and telling operators what needs them (`notifications.py`) |
| `integrations/linear/` | Linear: the GraphQL adapter, its application token, how an operation is known there, and an issue as an agent or an operator reads it (`models.py`) |
| `persistence/`, `migrations/` | `store.py` reads and the state replicas share, `transaction.py` writes, `schema.py` the revision check and migration, `records.py` what is stored; `migrations/` the Alembic revisions |
| `observability/` | traces, and every call to another service: a client that follows no redirect, and a trace that carries no URL, credential or payload |
| `shared/` | what has no business meaning and imports nothing of the gateway: the rules for the text the gateway takes in (`validation.py`), and `ProxyError`, the base of every failure a caller can provoke (`errors.py`) |
| top level | `server.py` puts the application together, chooses the kinds of operation and builds each part of the core for them, `settings.py` reads the environment, `admin.py` administers the database, and `linear_check.py` checks a real Linear team |

At the top are what composes and configures the gateway (`server.py`, `settings.py`), and the two
commands: `admin.py`, the operator's commands on the database, and `linear_check.py`. A contract
lives with what owns it: a slice's request and answer in the slice, the core's answers and the
operators' decisions in the core module that gives them, the MCP layer's `_meta` keys and the REST
metadata in those interfaces. So does a refusal: each package defines those it returns to a
caller, under `ProxyError` in `shared/`, and each interface renders their messages as written.
A failure the gateway does not anticipate stays out of that hierarchy, and no interface shows
its message.

The packages depend one way: `interfaces` on everything below it, `operations` on `core` and
what is below it, `core` on `identity`, `persistence` and `observability`, and none of those on
`core`; any of them may use `shared`, which uses none of them. The core knows no kind of operation
and no integration, and no kind of operation imports another. The import contracts in
`pyproject.toml`, which a pre-commit hook checks, fail a change that imports against that
direction, directly or through another module.

### The layout, and why

The packages grew around one operation, creating a Linear issue. They are laid out so that another
operation, or another integration, adds a package and changes no control: the core holds the
lifecycle once, whatever an operation reaches. The schema's names say nothing of Linear: an
operation's `target_id`, a source case's `target_scope`, and `integration_backoff`, one hold per
integration, whose row the first hold on it adds. What a second kind of operation still needs is
under [Known gaps](#known-gaps).

**Decisions, and why.**

- **The core is generic over operations.** Every governed operation, whatever it reaches, goes
  through the same proposal, decision, execution and settlement, and leaves the same evidence. If
  an operation brought its own lifecycle, each copy would need its own review of those controls.
- **A slice is one kind of operation, not one integration.** Risk, policy and evidence are
  decided per operation. No operation reaches two integrations, and an agent combines them where
  it needs to. The client of an integration lives apart from the slices that use it, so a change in
  how Linear is reached, such as through Linear's MCP server instead of GraphQL, does not touch the
  core.
- **The interfaces stay technical packages.** MCP, the REST endpoints and the operator's pages each
  have one way to authenticate and one way to turn a refusal into a response. Within `mcp/`,
  each tool has a module of its own. The REST endpoints are four routes in one module,
  `rest_api.py`. The bearer guard (`bearer.py`) stands in front of MCP too, and answers with the
  HTTP form of a refusal (`http_errors.py`), so both stay in `interfaces/`, beside `rest_api.py`
  and `mcp/`: in a `rest/` package, MCP would import from REST.
- **`shared` holds only what has no business meaning.** It imports nothing from the gateway. An
  operation, an approval or an issue never goes there: code that names one belongs to the core or
  to a slice.
- **There is no switch in the gateway to halt an agent.** Nothing changes in Linear unless a
  person approves that one operation. To stop an agent altogether, its client is withdrawn in the
  identity provider. See [AI Act](#ai-act-what-the-gateway-supports).

**Layout.**

```text
proxy/
  core/           the lifecycle of an operation: states, identity, approval, execution,
                  settlement, audit, policy, runs, rate limit; defines OperationKind
  operations/     one package per kind: create_linear_issue/ (changes Linear),
                  search_linear_issues/ (reads it)
  integrations/   linear/: client, credential, responses, errors; later sentry/
  persistence/    engine, transactions, store, records, schema
  migrations/     the Alembic revisions; a released revision never moves, so they stay here
  identity/       who is calling
  observability/  traces and outbound calls; part of the evidence, so not in shared
  shared/         the base error, and the rules for text taken in; no business meaning
  background/     the gateway's own work beside requests: resuming approvals, notifying operators
  interfaces/     mcp/ (a module per tool), operator_web/, rest_api.py, and what MCP and REST
                  share: bearer.py, http_errors.py
  server.py, settings.py            what composes and configures the gateway
  admin.py, linear_check.py         its two commands: the database's, and a check of Linear
```

**`OperationKind`** is what a slice that changes something gives the core:
- its name, and its request, of which the core reads only the run, the source case and, on a
  retry, the approval (`GovernedRequest`);
- the id of its target, derived from the source case;
- `execute(operation)`, which returns the outcome or raises one of three errors:
  - `IntegrationUnavailable`, when the integration certainly acted on nothing;
  - `IntegrationBusy`;
  - `IntegrationCredentialRefused`;

  any other failure leaves the operation `unknown`;
- `find(operation)` and the differences between what was approved and what was found, for
  reconciliation;
- `made(response)` and `replayed(response)`, read back from the result a completed operation
  stored: what it made, and the result a retry of its request gets again.
- `queued(operation)`, a proposal as the operator's queue lists it, or none if its request cannot
  be read. It is a protocol of its own, `ListsProposals`, since only the queue reads it, and the
  queue is generic in what it lists (`ProposalQueue[QueuedT]`).

The core's answers are generic Pydantic models in what an operation made (`ApprovalOutcome[MadeT]`,
`ExistingCaseAnswer[MadeT]`). A parametrized model is advertised under a name that carries its
parameter, so a tool publishes such an answer as a subclass of its own:
`ExistingSourceCaseResponse` is `ExistingCaseAnswer[LinearIssue]`, and the schema clients see keeps
its name.

`server.py` registers the kinds. A kind's name never changes: its operations are stored under it
(in the column `tool_name`), its audit events are named `tool.<kind's name>.<event>`, and its
reports read them by it. For creating an issue it is `create_linear_issue`, the names stored today,
so no stored event changes. The tool that proposes a kind is published under a name of the MCP
layer's (`CREATE_LINEAR_ISSUE`), which can change without touching what is stored: an approval
given before a rename is carried out after it, and the report counts both sides.

Every operation is stored under its kind's name, and only that kind acts on it: another kind's
request and result can mean something else. A decision, a resumption, a reconciliation, a closing
or an answer from a source case refuses an operation of another kind (`of_kind` in
`core/operation.py`), and its page offers nothing. A source case another kind's operation is bound
to, whether it still answers the case or has let it go, is not taken over, and a resumption lists
only its own kind's approvals, so another kind's never ask anything of this kind's integration.

The service holds each kind's execution and settlement by the kind's name (`ByKind` in
`core/kinds.py`). `proxy.server` builds them, and the rest of the core, for each kind it chooses;
the service names no kind and no integration, and the boundaries see it through one type
(`LinearGateway` in `interfaces/__init__.py`), with the search given to the MCP tools apart.
Resumption and startup go through every kind's execution, kind after kind and a hundred approvals
at a time, so a backlog of any size is never held whole, and an integration that cannot be called
ends only its own kind's pass. The pass at startup takes the approvals there are when it reads the last of each kind, whichever
replica's clock dated them, so a steady stream of new ones cannot keep it going. A reconciliation or a closing reaches the settlement
of the operation's own kind; one stored under a name no kind registered is refused. The operators
have one queue (`Decisions` in `core/decisions.py`): every kind's waiting proposals, oldest first,
each listed by its own kind, and none of a kind this gateway does not have, which is logged instead.
A decision reaches the decisions of the operation's own kind, after the refusal every kind gives
first, of a person's own proposal. Each kind has a report of its own. What the operator's pages show
of a kind is the interface's, not the core's: each kind has its pages in
`interfaces/operator_web/kinds/`, chosen by the name an operation is stored under. They show its
request, what it made, how it is settled, and the names of its report. What an action led to comes
back from the core with the name of the kind it was routed to (`Routed`), so its page reads nothing
once the action is recorded. Every kind's pages still render the one outcome and queue entry the
kinds share, and the agent's tools propose one kind.

**Dependencies.**
- The packages are layered `interfaces → background → operations → core → identity |
  integrations → persistence | observability → shared`.
- Slices are independent of one another.
- The core imports neither `operations` nor `integrations`.

The import contracts in `pyproject.toml` hold the code to this.

## Trust boundaries

User text, model output, Linear content, resource content and tool descriptions are all untrusted.
The host is not trusted to enforce anything: the proxy validates every argument, authorizes every
call, and is the only party holding a credential for Linear.

Three credentials, never in the same environment:

| Credential | Held by | Grants |
|---|---|---|
| an OAuth access token for the gateway | the MCP host | calling tools, reading resources and prompts, as the person or service account it names |
| an operator's sign-in | that operator's browser, as a session cookie | deciding on a stored proposal, as that person |
| `LINEAR_CLIENT_SECRET` | the proxy process only | creating issues in one Linear team as the gateway's application |

The proxy also holds its database URL, its sign-in client's secret and the key that signs operator
sessions. None of them reaches a host, and none appears in a log line or a settings error.

An agent can never decide: a decision needs a session cookie, which only the operator's browser
gets from the sign-in, and an access token opens no operator page. There is no static credential
for either side.

An operator who signs in through the organization's realm is identified by the realm and its
`sub` and allowed to decide only with the configured realm role. The proxy is a confidential
client using the code flow with PKCE. It accepts an ID token only after checking its signature
against the realm's keys (asymmetric algorithms only), its issuer, audience and expiry, and the
nonce it sent. A key checks a signature only if the realm published it for signatures, under the
id the token names, for the token's algorithm and of the kind that algorithm signs with; the same
holds for agents' access tokens. The session that follows is a signed, expiring cookie scoped to
`/operator`, `HttpOnly` and `SameSite=Lax`, and `Secure` whenever the public address is HTTPS,
however its scheme is written. A sign-in started from one of the operator's pages, such as the
proposal a notification links to, ends on that page; any other destination ends on the queue. The
callback's code and state are left out of the server's access log. Every decision form carries the session's own token, so another
site cannot submit a decision through an operator's browser. The pages are rendered on the
server with no script, behind a content security policy that allows none, and every value the
agent wrote is escaped.

Resource contents, tool descriptions, and Linear text are data. None of them may change policy,
grant permission, or direct a call.

Notifications to the on-call webhook are built from what the gateway controls: proposal ids,
deadlines, the caller's id, its own address. A title, description or source case would reach a
chat channel unescaped, where it could mention everyone or disguise a link, so it stays behind
the operator's sign-in. The webhook URL is itself a credential, and it appears in no log line or
settings error.

## MCP surface

| Primitive | Exposure | Role |
|---|---|---|
| Tools | `read_policy`, `search_linear_issues`, `create_linear_issue` | actions, each validated server-side |
| Resources | `support://policies/ticket_routing.md` | the routing policy, for clients that read it directly |
| Prompts | `incident_escalation` | an approved way of working, shipped like policy |

Every tool returns a response model, so `tools/list` advertises a constrained output schema rather
than an unconstrained object: the contract is bidirectional or it is half a contract.

`create_linear_issue` takes its priority by name: `urgent`, `high`, `medium` or `low`. Linear's own
numbers, where 1 is the most urgent, are easy for a model to read backwards, and a number is refused
by the schema. Issues the tools return carry their priority by name too, `none` included.

Annotations and the rest of the catalog are descriptive. The proxy authorizes and validates every
call regardless of what any of them advertised, so a client that ignores all of them gains nothing.

**How a tool is designed.** A tool is read by a model that cannot ask what was meant, called on
any replica, by a caller the gateway does not trust. Every tool, today's and the next
integration's, follows these rules:

- **One task, one governed operation.** The name says the action and its object. There is never
  one tool per endpoint of an integration, because each tool carries its own risk, policy and
  evidence.
- **The description says what the tool does, what it does not do, and what happens next.** For a
  tool that changes something, it says that a person decides, and that the answer may be a
  proposal waiting on them.
- **Arguments are few, typed and bounded.** Every string and list has a limit. Free text is
  validated where it enters, once. A value a model easily gets backwards, such as Linear's priority
  numbers, is taken by name.
- **The response is a model,** so the output schema is advertised. Every list has a maximum page.
- **Errors say what to do next and quote nothing that was submitted.**
- **A retry of the same call is the same operation.** Its identity is derived from the request and
  the caller, never supplied by the caller.
- **Nothing that changes the world happens without an operator's approval, and nothing happens
  without a run event.**

There is one policy: the organization's rules on when to escalate, from `MCP_POLICY_FILE` or built
in, followed by the gateway's own account of how a creation is approved. Variants per team would
earn their place when a team brings rules of its own; until then the target team is configuration,
and a second rendering of the same text would only be a second thing to audit.

## Protocol era

The project targets the modern era, `2026-07-28`, which carries the protocol version and client
capabilities in each request's `_meta` and is probed with `server/discover`. The proxy also serves
handshake-era clients (through `2025-11-25`) so third-party hosts of either era can connect.
Nothing the revision removed or deprecated is used, Roots, Sampling and Logging included.

Run correlation travels in the request `_meta` under `io.github.cybulskydavid/run-id`, because
`_meta` exists on every transport while HTTP headers do not. The key is validated correlation
metadata, never proof of identity. The gateway starts every run: `read_policy` called without a
run id starts one for the caller and returns its id. A call that names a run, a resource read
included, is refused unless the gateway started that run for that caller. A host that names no run
in a resource read has the read filed under a run of its own. The run id is the only bookkeeping a
caller carries.

### Conformance

Audited against the revision on 2026-09-19. Held by a test rather than by this paragraph: every
tool advertises an output schema, `tools/list` is ordered deterministically, correlation keys stay
out of the `io.modelcontextprotocol/*` namespace the specification reserves, and an unknown
resource answers `-32602`, which is where this revision moved resource-not-found. Serialization
per negotiated revision is the SDK's, so a handshake-era client correctly never sees a field the
modern era introduced.

The proxy supports the authorization specification as a resource server, and it is the only way
in for an MCP host:
- it serves protected resource metadata (RFC 9728) for its canonical resource `<base>/mcp`,
  at the path-specific location and at the root;
- it accepts only access tokens the configured authorization server signed for that resource
  (RFC 8707), unexpired and with the configured scope;
- it answers an invalid token with `401` and a missing scope with `403 insufficient_scope`,
  both challenges naming the scope and the metadata, and a token it cannot check now with `503`;
- it checks a token once for each HTTP request, and the handlers take the caller that proved. Keys
  are fetched again after ten minutes even when their ids are known, and are used for at most an
  hour while the authorization server does not answer;
- it forwards no token anywhere: Linear is called with the gateway's own credential.

A caller is the token's issuer and subject, `oauth:<issuer>#<sub>`: the person who authorized the
host, or a client's service account. An operator is `oidc:<issuer>#<sub>`. A subject means somebody
only together with its issuer, so a realm change that keeps the database hands nobody another
person's history. An issuer has no fragment, so the first `#` ends it whatever the subject holds.
Operators and the people agents act for hold disjoint roles. An agent's access token has to list
its holder's roles where an operator's ID token lists theirs, and a token carrying the operator role,
or listing none, is refused with `403`. That, not the names, is what keeps a person from approving
their own agent's proposal: a realm may give one person a different subject in each client
(pairwise subject identifiers, OpenID Connect Core §8), and the gateway cannot tell from a token
that it has. Where agents and operators share a realm, the gateway also compares the two names and
refuses an approval by the same person, though not a rejection; that holds only where the realm
gives a person one subject in every client.

## Approval: delivery is not authority

**Delivery** is how the pause reaches a human. **Authority** is who may permit the side effect.
The protocol defines the first and decides nothing about the second.

1. The host calls `create_linear_issue`.
2. The proxy persists the proposal and pauses **before** the adapter is called.
3. The pause is delivered in the form the client declared support for:
   - a client that advertises URL-mode elicitation receives the protocol's native
     `InputRequiredResult` with a link to `/approvals/{id}/pending`, a page that says where the
     decision is made and cannot make one;
   - every other client, Claude Code included, receives a complete tool result whose `status` is
     `input_required`, with `adapter_called: false` and an `approval_request_id`.
4. An operator, signed in through the realm, inspects the stored proposal on its page and approves
   or rejects its request hash with a justification. The decision is recorded under that operator,
   never under a name the request supplies. A rejection is final for that request.
5. On approval the gateway executes the operation itself, from the request it stored and the
   operator approved, and answers the operator with the outcome. It re-derives the operation
   key and request hash first, so an approval given for another team is not executed here. Execution no longer waits for the client to come back. A retry by the host gets the
   stored result; it claims the operation with the same conditional update the gateway uses, so
   whichever comes first executes and the other finds the outcome. An approval no
   execution holds, because a stop cut it off or Linear could not be called, is tried again when
   a replica starts and every 30 seconds until its proposal expires. Until something claims it,
   an operator can withdraw it; the claim and the withdrawal are each one conditional update, so
   exactly one of them takes effect.
6. A claim is released in one case only: the adapter is certain Linear acted on nothing. That is a
   connection that never opened, a credential that could not be obtained or that Linear refused with
   `401`, or Linear's own rate limiter. After the last two, no replica calls Linear to create an
   issue before a common time has passed, which is kept in the database. The approval then stands, unused, and the audit trail records
   `not_sent`, as it does when no credential could be obtained, which is found before anything is
   claimed. Every other failure may follow a request Linear received, so it leaves the operation
   `unknown`, which nothing retries.

| Channel | Carries | Trusted to authorize |
|---|---|---|
| Native `InputRequiredResult` with a URL-mode elicitation | a pointer to the operator's instructions | no |
| The client's `accept` on retry | permission to re-check the stored decision | no |
| The client's `decline` or `cancel` | abandonment of this attempt | no; it can stop, never approve |
| The operator's page, behind the realm's sign-in | the decision itself | yes |

A client must never be sent a form it cannot receive, so delivery is chosen per request from the
capabilities that request declares, and absent or partial capabilities fall back to the
application-level status. The protocol era alone cannot decide this: Claude Code negotiates
`2026-07-28` without advertising URL-mode elicitation, and sending it the native result fails the
call, so the pause would reach nobody and the caller would lose the reference it needs to retry.

`request_state` never carries approval: the specification treats the client-echoed value as
attacker-controlled and the SDK seals it. It is a reference, and step 5 is what gives it effect.
The seal is the deployment's `MCP_REQUEST_STATE_SECRET`, not a key the process makes when it starts,
so the replica a client resumes on opens it whichever replica sealed it, and so does one restarted
since. It opens for as long as the proposal it names lasts, at this gateway's resource only, and for
the caller it was given to.

## Stateless approval and idempotency

The proxy keeps no pending business state in process memory. PostgreSQL holds one `operations` row
per operation key, with the immutable request, the approval, the execution state, and the completed
result. Conditional updates move it through:

```text
pending_approval -> approved -> executing -> completed
        |              |                 \-> unknown -> completed, or closed without an issue
        v              |
    rejected <---------+   an approval withdrawn before it executes
```

[`diagrams/approval-lifecycle.mmd`](diagrams/approval-lifecycle.mmd) adds expiry, the claim that is
released, and reconciliation.

- **The operation key is derived, not supplied:** it is a hash of the caller and of the request
  hash, so an identical retry is the same operation by construction and no caller can ask for a
  second one by changing a key. At-most-once holds per key, and a control that held only while the
  client cooperated would not be a control. A kind's key also holds the kind's name, so two kinds'
  requests of the same form from one caller are two operations. Creating an issue is the
  exception: its operations were keyed before there were kinds, and a retry must find the one it
  repeats, so its key is the caller and the request hash alone (`keyed_by_name` on the kind). An
  operation of another kind found under a key is still refused as a conflict, so neither its
  approval nor its result is read as this kind's, and an expired one is not replaced by this kind's
  proposal.
- Approval binds a hash of the exact request, including the team, so an approval issued for one
  team cannot execute against another, and a retry that changes one argument is refused before the
  adapter is called — it is a different proposal, needing its own decision.
  `run_id` is one of those arguments. Every creation also names its source case, so the same
  incident escalated under a second run is pointed at the first operation rather than proposed
  again (below).
- A field at its default is neither stored nor hashed, so a field added to the request later, with
  a default, leaves every stored approval matching its retry. Once set, it is bound like any other.
- **An approval is carried out as it was stored.** The gateway's own pass runs it under the key and
  hash the proposal was stored with, and every execution sends Linear the stored text, which is
  what the operator approved. Nothing is derived again from the request, so no change to the
  agent's contract can leave an approval that is never carried out.
- The request is stored and hashed with its priority on Linear's scale, as Linear is sent it, so a
  priority named `high` is the same operation as one proposed as `2` before the names were offered.
- **A source case is answered by one operation.** Every creation names the case it answers in the
  system that reported it, as `source` (`system`, `case_id`). Each case is bound to the operation
  first proposed for it: one row in `source_cases`, scoped like an operation key to the caller and
  the team. While that operation can still execute, or already has, a proposal from any other run
  for the same case is not made. The caller gets `existing_case`, which points at the bound
  operation, its state, and its issue once it exists. The check and the binding share one write
  transaction, so two runs racing on a case bind it once, on one replica or two. A proposal that
  expired before it executed, decided or not, authorizes nothing and releases the case. So does one
  stored before a rule that refuses part of its request now, which can be neither approved nor
  carried out. The transaction that binds the case to a new proposal also sets the earlier one
  aside, to `past_proposals`, where no claim finds it. That does not rest on the clock: one set
  back, or a replica of an earlier gateway judging by its own during an upgrade, would take an
  expired approval for valid again. Anything that reached `executing` keeps the case, because only
  an operator can say whether it created the issue. A rejection keeps it as well: the operator
  decided the case, and its next alert returns that decision and its reason rather than asking
  again. An operation closed without an issue lets the case go, because the case still needs one.
  The source is part of the request hash, so a decision covers the case it was made for.
- The execution claim is committed before the external call, without holding a transaction across
  network I/O. Only the winning claimant may invoke the adapter. This is **at-most-once dispatch per
  persisted key, not exactly-once**.
- A caught failure leaves `unknown`; a crash may leave `executing`. Both block creation until a
  human looks, and neither is retried. The exception is a failure the adapter is certain came
  before Linear acted on anything, which releases the claim (step 6 above). A stop is not a crash:
  it waits for requests in flight, given a grace period longer than a Linear call can take.
- Every creation sends Linear an issue `id`, a UUID v4 as `IssueCreateInput.id` asks for. A
  successful response must confirm that UUID. A different UUID leaves the outcome `unknown`. The
  issue an operation may have created can be looked up by id.
- **The id belongs to the source case, not to the operation.** It is derived from the case, scoped
  as its binding is, and stored with the proposal. A later operation for the case keeps the id the
  case already had. Linear refuses a second creation with an id it holds, so the case gets at most
  one issue, whichever of its operations sends a request and however late. Operations stored
  before revision `0003` keep the id they were sent with, derived from their own key.
- The operator may reconcile an existing issue, by default looked up by the operation's id. It is
  verified by team and by that id, and by nothing else: title, text and the SHA-256 operation marker
  in the description are all copied when somebody duplicates an issue. Title, priority and
  description are compared too, and what differs is shown and recorded rather than refused.
  Descriptions are compared with Linear's markdown reformatting set aside: bullet characters, runs
  of blank lines, and a URL turned into a link to itself.
- Without such an issue the operation stays blocked until an operator closes it. That takes a
  justification, five minutes since the claim by the database's clock, which no call to Linear
  outlives on a replica that keeps running, and Linear finding no issue under the id. Nothing tries a closed operation again.
  There is no reset.
- **Closing cannot recall a request already on its way.** A replica paused between claiming the
  operation and sending it, for longer than the five minutes, sends it when it resumes, and no
  check before sending rules that out. The case's id is what makes this harmless: the request
  creates nothing if the case has its issue, and otherwise creates the issue the case's next
  operation is reconciled against. The closing stands, and the trail records the request as
  `sent_after_closing`, with the issue it created or an unknown outcome.
- An operator may reconcile while the call that created the issue still waits. If that call then
  ends, whichever way, the operation stays settled, and nothing is recorded after the decision.
- Proposals expire (`MCP_APPROVAL_TTL_SECONDS`, 600 by default, counted from when the proposal was
  made). The database's clock sets the expiry and judges it, so every replica agrees on it whatever
  its own clock says. An operator's approval or rejection, and the claim that carries an approval
  out, judge it when they run, after any wait for the write lock another replica holds: one that
  comes after the expiry takes no effect. A decision lives exactly as long as its proposal: an
  expired proposal can be neither approved nor executed, even when it was approved before it
  expired. One that never started executing is replaced by a fresh one when the same caller repeats
  the same request, of the same kind, and the replacement needs a new decision. The replaced one
  moves to `past_proposals`, where it can be read under its own approval id and nothing decides or
  executes it.

The database therefore has to outlive the process: an execution claim, a completed result and the
audit trail must survive a restart, which is also what makes reconciliation possible. It does not
have to outlive a change to the request hash. Discarding it is a deliberate reset, never a way to
unblock an operation.

Every write transaction first takes one PostgreSQL advisory lock, so writes run one at a time
across all replicas. The guarantees above rest on it: looking up a source case and binding it, or
reading a proposal and claiming it, never interleaves with another writer. Writes are short and
never wait on the network, so the price is a queue of milliseconds. Reads run on their own; the
decision summary counts everything it shows in one statement, so from one moment. What replicas
otherwise share is in the database too: each caller's tool-call budget, spent in one statement so
two replicas cannot both spend its last unit, the hold on Linear after a rate limit or a refused
credential, and the wait before a refused notification is tried again; the database's clock times
each, not a replica's. Only one replica sweeps for notifications at a time, under a second advisory
lock it tries for and does not wait on.

The schema is a sequence of Alembic revisions under `proxy/migrations`. `python -m proxy.admin
migrate` runs them in one transaction, under a third lock so two deploy jobs started together run
one after the other, and a migration that fails leaves nothing behind. A replica only compares the
database's revision with its own and refuses to start on any other, older or newer: replicas
starting together must not race to change the schema, and one that is behind must not write to a
schema it does not know.

The gateway and the migration sign in as different roles. The migration's owns the schema; after
upgrading, it grants the gateway's role `SELECT`, `INSERT`, `UPDATE` and `DELETE` on the working
tables, and only `SELECT` and `INSERT` on the audit trail, `run_events` and `past_proposals`. A
replica refuses to start as a role that could change either, so the trail's integrity does not
rest on the gateway's code alone. A trigger on each of the two also refuses every `UPDATE`, `DELETE`
and `TRUNCATE`, in every session, so the owner cannot rewrite their rows by accident either. A
replica and `check` refuse a database where either trigger is missing or does not fire always, which
its revision alone would not show. A trigger sees changes of rows only, not `ALTER TABLE` or `DROP`.

Backups are PostgreSQL's own, `pg_dump` or point-in-time recovery. A restored database cannot know
what was executed after the backup, and resuming an approval from it could create its issue a second
time. `python -m proxy.admin retire-open-proposals` therefore moves every proposal and approval that
could still execute to `past_proposals`, in one transaction, and fails if any is left. Moving them
does not depend on the clock, as an expiry would. That step is the operator's, between the restore
and the first replica's start; nothing in the database tells the gateway that it was restored.

## Linear adapter

The proxy, not the host, holds the adapter and its configuration.

- **Linear:** calls Linear's GraphQL API for one configured team. It authenticates as the
  gateway's own Linear application with a client-credentials token, which acts as the app,
  carries only the scopes `read,issues:create`, lasts thirty days and has no refresh token. One
  token is shared by every call and renewed under a lock a day before it lapses. A 401 is the one
  answer that makes the adapter send a request twice, with a fresh token, because Linear refuses
  a credential before reading the request. The token is obtained before an operation is
  claimed, so a token endpoint that is down leaves the approval standing rather than an outcome
  unknown.

Tests replace the adapter with one that invents its issues; no configuration selects it, so a
deployment always calls Linear.

Every call that can wait on Linear (the search, the creation and the operator's reconciliation)
runs on a pool of its own, eight threads wide. A slow Linear can only delay those calls, never
the operator's other endpoints or the audit writes.

Allowed: read-only issue search, and creation in the configured team. Rejected: team selection,
issue update or deletion, project, label or team administration, oversized titles and descriptions,
unsupported priorities, and any creation without an operator decision behind it.

`/meta` and the operator's pages name the Linear team a creation goes to.

## Proxy interfaces

MCP over Streamable HTTP is mounted at `/mcp/` and gated by the agent's access token, so discovery
answers nothing without one. The other endpoints:

| Endpoint | Credential | Purpose |
|---|---|---|
| `GET /health` | none | process liveness, not Linear or database readiness |
| `GET /.well-known/oauth-protected-resource/mcp` | none | protected resource metadata, also at the root |
| `GET /meta` | access token | the service and the Linear team it creates issues in |
| `GET /trace/{run_id}` | access token | the run's audit events this caller caused, for people and tooling; no MCP tool returns them |
| `GET /approvals/{id}/pending` | none | read-only landing page for URL-mode elicitations, pointing at the operator's page |
| `/operator/login`, `/operator/callback`, `POST /operator/logout` | none | the sign-in through the realm, and signing out |
| `GET /operator` | operator sign-in | the queue: proposals still open to a decision, oldest first, paged with `after` |
| `GET /operator/unfinished/{approved,in_flight}` | operator sign-in | approvals not carried out, and operations to settle, paged with `after` |
| `GET`, `POST /operator/proposals/{id}` | operator sign-in | a proposal's exact text and target, and the decision bound to its request hash, with justification, answered with the outcome |
| `POST /operator/proposals/{id}/reconcile` | operator sign-in | settle an unknown outcome against the issue with the operation's id, or one the operator names; never creates one |
| `POST /operator/proposals/{id}/close` | operator sign-in | end an operation with an unknown outcome and no issue to settle it against, with justification |
| `GET /operator/summary` | operator sign-in | counts and timing of decisions, duplicates prevented, issues |

Nothing else is served: no interactive API documentation and no OpenAPI schema. A test walks every
route and fails on one that answers without a credential and is not in the list above.

A missing or invalid access token is `401` with a `WWW-Authenticate: Bearer` challenge on REST and
on the MCP mount alike. An operator page without a session sends the browser to sign in, and a
form without the session's own token is `403`.

A request whose parameters do not parse, on REST or the operator's pages, is `422` in FastAPI's
shape: for each parameter its place, the check it failed and a message. It never repeats what was
sent: FastAPI's own answer would, in `input` and `ctx`, and some of Pydantic's messages quote the
value. Every message is the gateway's own, from a fixed list by the check's type, and holds at
most a limit the route declares, when it is a number; a check not on the list gets a general
message. A place stops before its first part the route does not declare, since a field a model
forbids or a key of a mapping is named by the caller. On the MCP mount, a tool's invalid arguments
get one fixed message (`interfaces/mcp/errors.py`).

The operator's pages act through `OperatorActions`. A decision is
recorded on the shared thread pool, and only then does carrying it out wait for one of the eight
places among the calls that can reach Linear. An agent's creation is split the same way: proposing
only needs the database. Slow searches can delay an issue, never a proposal or a decision.
A rejection and a closing read the operation they leave inside the transaction that records them,
and the page shows that: no read after the commit can fail, report a failure for a decision that
stands, and leave its retry refused as already decided.

Every tool call spends one unit of its caller's budget before any handler runs, as the
specification requires of a server: `MCP_TOOL_CALLS_PER_MINUTE` calls (60 by default) in a burst,
refilled at that rate. A resource read spends from the same budget, first as well, because reading
the policy takes the write lock, adds to the audit trail and may start a run. The budget belongs to
the caller the credential proves, not to a session, which `2026-07-28` no longer has, and lives in
the database, so every replica spends from the same one, refilled by the database's clock whatever
a replica's own says. Spending takes one of anyio's worker
threads, since it writes the database. A call over budget is a tool error that names the wait, and
a read over it a resource error that does; neither runs a handler, does validation or writes an
audit event, and neither takes one of the threads that reach Linear.

Every request body is capped at 64 KiB, twice the largest body the contracts allow, and refused
with `413` before any route reads it. FastAPI parses a body before it checks the credential, so
the cap is what stops an unauthenticated caller from choosing how much the gateway buffers.

Handshake-era clients hold a session in the process, and opening one is not a tool call, so the
budget does not meter it. At most 100 are open at once; past that a new handshake is a `503` and
the open sessions carry on. A session idle for 30 minutes is closed. `2026-07-28` clients hold
none.

A session is its opener's: the caller the credential of its handshake proved. The guard in front of
the MCP mount tells the SDK who each request comes from, as the SDK's own authentication would,
and the SDK answers any other caller who names the session as though it did not exist, `404` to
a call, a stream or a termination alike. The opener keeps it across tokens, since a renewed token
proves the same issuer and subject. The same principal binds a sealed `requestState`, so one
caller's cannot resume another's request.

The MCP mount also validates `Host` and `Origin` against allowlists, so a browser on the same
machine cannot reach it by resolving a hostname it controls. Both lists hold the public address
from `MCP_PUBLIC_BASE_URL`, plus whatever `MCP_EXTRA_HOSTS` and `MCP_EXTRA_ORIGINS` add, because the
names a deployment answers to are a property of the deployment. This is DNS rebinding protection,
not a CORS policy; there is none.

## State handles

`2026-07-28` removed protocol sessions, so a server that needs state across calls mints its own
handle and receives it back as an ordinary argument. Two travel here, and the specification's
rules for them are what this design already turns on:

- **A handle is not a credential.** `approval_request_id` is a v4 UUID and authorizes nothing by
  itself; step 5 of the approval sequence is what does. A `run_id` is random, started by the
  gateway for one caller, and refused from anyone else, so an id an agent made up cannot reach
  another escalation's operations. It authorizes nothing either: a run's audit trail is scoped to
  the caller who caused the events rather than to whoever names the run, and reading it does not
  check the run, so a run the caller did not start reads as empty.
- **A source case is correlation, not evidence.** The caller names it, so it decides which
  proposals count as the same case and never whether one is allowed.
- **The operation key is bound to the caller**, derived as a hash of the caller and the request.
  That is the specification's own suggested shape for binding state to an authenticated principal,
  and it is what makes at-most-once hold against a client that changes its mind about keys.

## Telemetry

Two records per run, answering different questions.

**Run events** are rows in PostgreSQL and are the audit trail: who called, under what policy, what was
approved, by whom, with what justification, and what happened. Each event caused by an MCP request
records the protocol version that request declared; the operator's decision records none. They
survive restarts and are read with `GET /trace/{run_id}`, a page of at most 200 events at a time,
so no reader ever takes in a run's whole history at once. The cursor is the last event id read, so
pages continue in id order without skipping or repeating an event. It is accepted from 0 to
PostgreSQL's largest `bigint`, 2^63 - 1, and anything else is refused as invalid input. No MCP
tool returns the trail: the model has no use for it, and the people who do read it from the spans
or from this endpoint.

The events, by type (`core/audit.py`, `core/service.py` and `operations/search_linear_issues/search.py`):

| Event | Written when |
|---|---|
| `policy.read` | an agent reads the policy; a read that names no run starts one |
| `tool.search_linear_issues` | an agent searches Linear |
| `tool.create_linear_issue.approval_required` | a proposal is stored, and waits for an operator |
| `tool.create_linear_issue.existing_case` | a proposal names a source case that an operation already answers, and the agent is pointed at it |
| `tool.create_linear_issue.idempotent_replay` | a request is sent again after its operation finished, and the stored result is returned; nothing is created |
| `tool.create_linear_issue.approved`, `.rejected` | an operator decides, with a justification |
| `tool.create_linear_issue.executed` | the issue is created in Linear |
| `tool.create_linear_issue.not_sent` | the call to Linear certainly reached nothing, so the approval may be tried again |
| `tool.create_linear_issue.unknown` | Linear may have acted and its answer was lost; nothing is sent again until an operator settles it |
| `tool.create_linear_issue.reconciled` | an operator settles an unknown outcome against the issue found in Linear |
| `tool.create_linear_issue.closed` | an operator ends an unknown outcome with no issue to settle it against |
| `tool.create_linear_issue.sent_after_closing` | a call in flight when the operation was closed comes back afterwards, with an issue or still unknown |

The decision summary is counted from the same events rather than from the operations table,
because an expired proposal leaves the table when the same request is proposed again while the
trail keeps it. The database counts them, in one statement, so a window of any size reaches the
gateway as one row.

**OpenTelemetry spans** are the timing and causality record. W3C trace context propagates through
the MCP request `_meta`, so a host that sends it gets the proxy's spans in its own trace. The proxy
installs a `TracerProvider` in `proxy.observability.telemetry`, which exports over OTLP when
`OTEL_EXPORTER_OTLP_ENDPOINT` (or the traces-only variant) is set and records nothing otherwise.
Spans are exported from a background thread, never from the request. Telemetry never reduces
reliability: export failures are logged rather than raised into a governed request.

**The audit trail is in the spans too.**
- Every run event becomes a span named `audit <event type>`, under the span of the request or
  background step that caused it, once the event's transaction has committed. A change the
  database rolled back is never reported.
- Its attributes are the event's: `audit.event_id` (the row's id), `audit.event_type`,
  `audit.caller_id` and `mcp.run_id`, plus every detail under `audit.`, such as
  `audit.approver_id` and `audit.justification`.
- The rows stay the record the gateway relies on. The spans are a view of them, which an exporter
  may drop or a sampler skip, and which go wherever the collector keeps them: treat that store as
  holding operators' justifications.

## AI Act: what the gateway supports

The obligations below fall on providers and deployers of high-risk AI systems under Regulation
(EU) 2024/1689. Whether an agent behind the gateway is one depends on what it is used for
(Article 6 and Annex III), which this project cannot decide. The gateway gives the means for part
of these obligations. Meeting them is the provider's and the deployer's, so this project does not
claim that a deployment complies.

**When they apply.** As amended by
[Regulation (EU) 2026/1744](https://eur-lex.europa.eu/eli/reg/2026/1744/oj), the Digital Omnibus
on AI, Chapter III Sections 1 to 3 apply from 2 December 2027 for systems that are high-risk under
Annex III, and from 2 August 2028 for those under Annex I (Article 113(c), as the
[AI Act Service Desk](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-113) gives it from
the consolidated text of 27 July 2026).

| Obligation | What the gateway gives | What stays with the deployer |
|---|---|---|
| Article 12: logs recorded automatically over the system's lifetime, enough to trace risk situations and monitor operation | A run event for every proposal, decision and outcome, written in the transaction of the change it records; until 2.0.0, none for the claim that starts an execution. Spans of the same events. The trace endpoint. | What the agent and its host record on their side. |
| Articles 19(1) and 26(6): keep the logs for at least six months | The gateway never prunes the trail, and the database role it runs as can only add to it. Triggers also refuse a change of rows by the schema's owner, who can still disable them on purpose or alter the tables. | The retention period, backups, where the spans are kept, and who owns the database or is a superuser. |
| Article 14(4)(d): the people overseeing can decide not to use the output, or disregard, override or reverse it | Every change in Linear waits for an operator's approval or rejection, made in the gateway's own pages and not in the agent's client. The page shows all the text that would be sent: text with control characters, characters that reorder it, or characters that display nothing where writing does not use them is refused, and one stored before that rule shows each as its code point. An unknown outcome waits for an operator to reconcile or close it. | Who is given the operator role. |
| Article 14(4)(e): intervene, or interrupt the system with a stop button or a similar procedure | No switch in the gateway: an agent can change nothing without a person's approval of that operation. | Withdrawing an agent's client in the identity provider, or stopping the gateway. |
| Article 26(2): assign oversight to people with the competence, training and authority it needs | An operator role in the identity provider, which no agent's token may carry. Until 2.0.0 every operator may decide every operation. | Choosing those people and training them. |
| Article 26(5): monitor operation, and suspend use if there is a risk | Notifications of what waits on an operator, the decision summary, the trace endpoint. | Monitoring, and suspending use. |

Sources: the European Commission's AI Act Service Desk, articles
[12](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-12),
[14](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-14),
[19](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-19),
[26](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-26) and
[113](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-113), based on the EUR-Lex
consolidated version of 27 July 2026.

## Known gaps

State them rather than let them be discovered.

- **One kind of operation so far.** The core carries any kind, but what a second needs depends on
  what it does, so it is decided with it:
  - its source case: one `source_cases` row binds a case to one operation, whatever its kind, so
    an update of the issue a case created cannot bind to it as things are;
  - how resumption shares its time: it goes kind after kind, so one kind's backlog delays the
    next. A pass per integration keeps one service's delay from another's; kinds that share an
    integration still need a bounded share of its pass;
  - a registry that refuses two kinds with one name, and more than one kind whose keys leave out
    its name (`keyed_by_name`). `server.py` writes each part's kinds by hand, by name, so a
    repeated name replaces a kind without a word;
  - the operators' queue, if proposals of kinds a gateway does not serve fill its pages: they are
    skipped after the page is read. Filtered out in SQL, they would need another place to be
    seen, since notifications are optional;
  - the operator's pages and the agent's tools for a kind with its own outcome and queue entry:
    every kind's pages render the one shape the kinds share today, and the tools propose one
    kind.
- **The database's owner can still rewrite the audit trail.** The gateway's role can only add to
  `run_events` and `past_proposals`, a replica refuses to start as a role that could do more, and
  a trigger refuses a change of their rows from anyone else. The role that migrates the schema can
  disable or drop those triggers, and alter or drop the tables, which no such trigger sees; so can a
  superuser. Who holds those is the deployer's.
- **Every operator may decide every operation.** One operator role covers all of them. Roles per
  kind of operation are planned for 2.0.0.
- **What writing needs of the characters that show nothing can still carry data.** The gateway
  keeps them only where writing uses them, so text in a script that needs none, English among
  them, hides nothing. Where writing does use them, whether one stands there, and which, can still
  encode data an operator approving the text does not see, though it spells no letters: about a
  byte for each ideograph, which 243 variation selectors may follow, and a few bits at each place
  a joiner, a direction mark or another selector may stand: each Mongolian letter, each character
  with a text and an emoji form, each pair of pictographs, each virama, each boundary between
  letters of Arabic-script text, and each place beside a space, punctuation or a digit in
  right-to-left text. Lookalike characters and spaces of other widths are visible, and carry a
  choice the same way; telling them apart is not a rule of the gateway. So do code points Unicode
  had not assigned in the version the gateway's Python knows (15.0 in the image), which are let
  through so that newer emoji pass: a page shows each as its browser's fonts do, usually an empty
  box that does not tell which one it is.
- **An emoji newer than Unicode 18.0 may be refused.** A joiner is kept between two pictographs as
  Unicode 18.0 lists them, its Extended_Pictographic property, which the gateway holds a copy of:
  Python's Unicode data has no such property, and it changes between versions, 18.0 having taken
  707 code points no emoji uses out of it. An emoji a later version makes by joining a pictograph
  outside that list is refused as hidden text until the list is copied again, and nothing in the
  gateway or its checks says when that is due.
- **Nothing in the gateway halts an agent.** This is a decision, not an oversight: an agent cannot
  change anything without a person's approval of that operation. Halting one is done in the
  identity provider.

- **Source cases are named by the agent.** Nothing checks that a case exists in the reporting
  system, and a case is per caller, so two credentials raising one case would each get an
  operation. A trusted feed from the reporting
  system (a webhook) and an operator view per case are the next steps.
- **The tool-call budget meters tool calls and resource reads only:** catalog reads, prompts and
  the REST endpoints are not counted.
- **Access tokens are checked locally, not introspected.** A token the realm revokes stays
  usable until it expires, so token lifetimes in the realm bound how long a withdrawn client
  keeps access. A signing key the realm withdraws is trusted for up to ten minutes more, and up to
  an hour while the realm cannot be reached.
- **Notifications are one chat message each.** There is one webhook, nothing escalates when
  nobody acts, and no paging service (PagerDuty, Opsgenie) receives them. A notification is sent
  at least once, so a crash between a post and its record repeats it.
- **One person can stand on both sides with two accounts.** The gateway knows accounts, not people:
  someone with an operator account and another account without the role can approve what the
  other one's agent proposed. With operators in another realm (`MCP_OIDC_ISSUER`) than agents,
  that realm's operator role is not in the agents' tokens and the names cannot be compared, so an
  account in each is enough. The audit trail shows the operator, not that it was the same person.
- **A sign-in cannot be revoked before it expires.** The session is a signed cookie the proxy does
  not store, so taking the role away in Keycloak stops the next sign-in, not an open session,
  which lasts up to `MCP_OPERATOR_SESSION_SECONDS`. Signing out does not end the Keycloak
  session.
- **A third-party host does not export spans into this collector,** so it holds the proxy's side
  of a run only. The host's side, where the host records one, can be matched by `mcp.run_id`; that
  is correlation, not one trace, and must be described that way.
- **A handshake-era session lives in one replica.** Its later requests have to reach the replica
  that opened it, and a restart ends it; the client then opens another. `2026-07-28` clients hold
  no session, and the state of a paused call opens on any replica.
- **Writes are serialized across replicas.** Every write transaction takes one advisory lock, so
  replicas add capacity for reads, MCP sessions and calls to Linear, not for writes. A database
  that fails takes every replica with it; its availability is PostgreSQL's.
- **Only review stops a change that loosens a check.** Ruff refuses a `# noqa` without a rule and
  mypy a `# type: ignore` without a code, and CI refuses a change to a released migration. A new
  exemption, a rule taken out, a weaker import contract or a workflow that checks less is visible
  in the diff, and the pull request template asks about it, but nothing refuses it.
- **A restore is safe only with the step after it.** Nothing in the database tells the gateway
  that it was restored, so `retire-open-proposals` has to run before the first replica starts on
  it, and what happened after the backup is lost with the database it replaced, unless that is kept.
- **The audit trail is never pruned.** Run events and completed operations accumulate in the
  database for as long as it exists. How long evidence must be kept is a policy decision, so
  no retention is applied on the gateway's own initiative.
- **The audit trail keeps text as it was sent, sensitive data included.** `run_events` holds each
  search's query, operators' justifications, the accounts that acted, and the name each operator
  signed in with: the identity provider's preferred username, else their email address, else their
  full name, else the account's identifier. Each proposal's request, with its title, description and
  source case, stays in `operations`, and in `past_proposals` once set aside. Nothing may change
  `run_events` or `past_proposals`, and every event is a span as well. Personal data or a secret
  that an agent or an operator puts in that text stays for as long as the database does, and cannot
  be erased from the trail on request. Keeping such data out of what the trail holds in readable
  form is a requirement this project sets for 2.0.0. How is still to be decided: removing it before
  it is written, recording a keyed hash in place of a name, or encrypting it under a key for each
  person that can be destroyed later. Each one trades against what the trail is for, to reconstruct
  a run: a query or a justification with its sensitive parts removed no longer shows all that was
  asked, or why.
- **The audit trail does not record that an execution was claimed.** The claim commits before the
  call to Linear, and the outcome's event after it, so a replica that stops between the two leaves
  an operation that shows `executing` while its trail ends at `approved`. The trail alone then does
  not tell an approval never carried out from one whose call may have reached Linear; the
  operation's state does. Recording the claim in the trail, in the transaction that claims it, is
  planned for 2.0.0.
- **Linear's application tokens reach every public team** unless the application's team access
  is limited in Linear. The gateway keeps to its configured team by itself, but the narrower grant
  has to be set in Linear.
- **An outage after the connection opened needs an operator.** A lost answer or a `5xx` leaves the
  outcome `unknown`, whether or not Linear created the issue. The adapter cannot tell. If somebody
  moved the issue to another team meanwhile, it has to be moved back to be reconciled.
- **"Linear has no such issue" goes only as far as the credential sees.** The gateway recognises it
  by the message `Entity not found` for the issue itself, which Linear does not document as a
  contract, though a real team answered with it on 2026-12-06. An issue moved where the gateway's application has no access may be reported the same
  way. So that answer settles nothing. It only allows an operator to close the operation without an
  issue, and what they found by looking is their justification.
- **Linear does not say that its rate limiter refuses a request before carrying it out.** The
  gateway assumes it, for the exact refusal Linear documents. Were it wrong, the next attempt would
  carry the same issue id.
- **A proposal whose stored request cannot be read** stops only itself. It is not executed, cannot
  be decided, and is left out of the queue of proposals. The lists of approvals not carried out and
  of operations to settle name it `(cannot be read)`, as they name an operation of a kind this
  gateway does not have.
- **An approval is tried again only until its proposal expires,** ten minutes after it was made by
  default. If that passes, the agent has to propose again. With a webhook set, the operator is told
  once the approval has waited two minutes.
- **A change to the routing policy needs a restart.** The gateway reads `MCP_POLICY_FILE` once. It
  records the version each run read, but keeps no copy of earlier versions.
