# Changelog

What changes for those who deploy the gateway. Versions follow
[Semantic Versioning](https://semver.org/).

## 1.0.0 (unreleased)

The first release. What the gateway does, and what it has been checked against, is in the
[README](README.md); how to deploy and run it is in [docs/operations.md](docs/operations.md).

The image is published as `ghcr.io/cybulskydavid/enterprise-mcp-proxy:1.0.0`, with an attestation of
the workflow and commit that built it. [Deploy the gateway](docs/operations.md#deploy-the-gateway)
shows how to check it and deploy that very image by its digest; in short:

```shell
gh attestation verify oci://ghcr.io/cybulskydavid/enterprise-mcp-proxy:1.0.0 \
  --repo cybulskydavid/linear-mcp-gateway \
  --signer-workflow cybulskydavid/linear-mcp-gateway/.github/workflows/release.yml \
  --source-ref refs/tags/v1.0.0
```

### For a deployment of an earlier build

The sections below compare 1.0.0 with the first build of the release branch, `e9acfb9`. A
deployment of an earlier build stops every replica, and then:

1. creates a second database role, for the replicas, and keeps the one it had as the schema's owner
   ([The state database](docs/operations.md#the-state-database));
2. runs `migrate` with `MCP_MIGRATION_DATABASE_URL` set to the owner and `MCP_DATABASE_URL` to the
   new role;
3. starts the replicas with `MCP_DATABASE_URL` set to the new role.

#### Breaking

- **The gateway runs as a database role that can only add to the audit trail.**
  `MCP_DATABASE_URL` is that role. `MCP_MIGRATION_DATABASE_URL`, the schema's owner, is read by
  `migrate` alone, which grants the gateway's role what it needs. A replica refuses to start as a
  role that could change or delete `run_events` or `past_proposals`.
- **The database refuses any change to the audit trail** (revisions `0004` and `0005`). A trigger
  on each audit table refuses `UPDATE`, `DELETE` and `TRUNCATE` in every session, the owner's
  included. A replica, and `check`, refuse a database where one is missing or does not fire
  always; a data-only restore with `pg_restore --disable-triggers` leaves them so, and
  [The state database](docs/operations.md#the-state-database) has the SQL that sets them up again.
- **Schema names that say nothing of Linear** (revision `0006`), for queries of your own:

  | Before | Now |
  |---|---|
  | `operations.linear_issue_id`, `past_proposals.linear_issue_id` | `target_id` |
  | `source_cases.linear_team_id` | `target_scope` |
  | `linear_backoff`, one row | `integration_backoff`, one row per integration (`integration = 'linear'`) |

  The audit events are unchanged: their details still name `linear_issue_id`.
- **The `read_audit_trail` tool is removed.** A host reads a run's trail with
  `GET /trace/{run_id}`, or from the spans. `/docs`, `/redoc` and `/openapi.json` are no longer
  served.
- **Text an operator could read differently from what is sent is refused.** Titles, descriptions,
  justifications and search queries may not hold bidirectional embeddings, overrides or isolates,
  control characters other than a tab, a line feed and a carriage return, private-use characters,
  noncharacters or interlinear annotation characters, nor the characters Unicode says display
  nothing, such as tag characters, zero-width spaces, soft hyphens, byte order marks and Hangul
  fillers, except where writing uses them: a variation selector after a character Unicode gives that
  variant, such as an emoji or an ideograph; a joiner beside a virama or between two letters of
  Arabic-script text, and a zero-width joiner beside one such letter, or between two pictographs,
  which it makes one emoji: two of Unicode 18.0's Extended_Pictographic characters, the first
  followed by nothing but U+FE0F or a skin tone; a direction mark (U+200E, U+200F, U+061C) beside a
  character with no direction of its own, such as a space, punctuation or a digit, or at an end of
  the text, where the nearest letter before or after it is right-to-left, and not beside another
  mark; and the Mongolian vowel separator before a final A or E. The flags of England, Scotland and
  Wales, written with tag characters, are refused. Text made only of blank Braille patterns counts
  as empty; a title is one line. The schema of each field says so. A retried call whose text breaks
  these rules is refused as input, and an operator whose justification does is told what to do. A
  proposal stored before the upgrade keeps its text and its hash: its pages show each character
  these rules refuse as its code point, marked, and one that holds such a character can be rejected
  but not approved. An approval of one, given before the upgrade, is not carried out: it stays
  approved until an operator withdraws it or it expires; its page says so. A proposal for its
  source case without those characters takes the case over from it, as from an expired proposal;
  a rejection of it, or a withdrawal of its approval, closes the case, as any rejection does.
- **Logger names follow the packages.** A filter on one of these needs the new name:

  | Before | Now |
  |---|---|
  | `proxy.governance.decisions`, `.execution`, `.settlement` | `proxy.core.decisions`, `.execution`, `.settlement` |
  | `proxy.interfaces.mcp_layer` | `proxy.interfaces.mcp.errors` |
  | `proxy.server`, for resuming approvals | `proxy.background.resumption` |

  Two are new: `proxy.core.audit`, for an audit span that could not be recorded, and
  `proxy.operations.search_linear_issues.search`. Span names and the tracer's name,
  `enterprise-mcp-proxy`, are unchanged. A span's `exception` event names the failure's class by
  its module, which moved: `proxy.errors.ApprovalPending` is now
  `proxy.core.errors.ApprovalPending`, and so on for each package's failures.

#### Added

- **The audit trail is in the spans too.** Each run event is also a span, `audit <event type>`,
  under the span of what caused it, started once its transaction has committed. It carries every
  detail of the event, the approving operator and their justification included, so the trace
  backend receives what the audit trail holds: give it the same access.

#### Changed

- **A search keeps the hold Linear's refusals put on the gateway.** While Linear is held, after a
  rate limit or a refused credential, `search_linear_issues` sends nothing and tells the agent why,
  and a refusal a search meets holds the gateway's other calls to Linear too. Before, a search
  called Linear regardless, and the agent was told only that the operation failed, with a
  reference to the logs.
- **A resource read spends the caller's tool-call budget.** A read over it is refused with the
  wait, as a tool call is, and reads nothing and records nothing. Before, reads were not counted,
  and each read of the policy took the write lock, added an event to the audit trail, and started
  a run when it named none.
- **A database at a revision the image does not know is refused with what to do,** at start, in
  `check` and in `migrate`, which then changes nothing. Before, `migrate` failed with a traceback.
- **An error of the state database no longer carries what was being written.** It names its
  statement, its SQLSTATE and the table, column or constraint the database reported, never the
  statement's values or the database's own message, which can quote them; `check` and `migrate`
  print the same. Before, a write that failed put what it was writing, such as an operator's
  justification, in the server's log and in the span that recorded the failure.
- **A connection to the state database gives up after 10 seconds,** unless the database's URL sets
  `connect_timeout` or the environment `PGCONNECT_TIMEOUT`. Before, psycopg waited 130 seconds, and
  a replica's request, `check` or `migrate` waited with it.
- **The image carries the OCI labels `source`, `version` and `revision`** when the release workflow
  builds it.
- **The image's dependencies are past the advisories published against them.** OpenTelemetry is
  1.45.2: before, parsing a request's `traceparent` took time quadratic in its length, and parsing
  its `tracestate` had no bound, and the MCP SDK parses both from every request an agent sends.
  certifi is 2026.11.20, without the
  emSign roots whose intermediate keys were compromised; the OTLP exporter trusts its bundle.
  urllib3 is 2.8.0 and PyJWT 2.15.1. OpenTelemetry's exporter brings two packages of its own,
  `opentelemetry-exporter-http-transport` and `opentelemetry-exporter-otlp-common`.
- **A `422` no longer repeats what was sent.** A request whose parameters do not parse, on REST or
  the operator's pages, still gets FastAPI's `{"detail": [...]}` with each parameter's `type`,
  `loc` and `msg`, but without `input` or `ctx`. Each `msg` is the gateway's own: a malformed
  approval id is "Input should be a valid UUID", a page size above the largest "Input should be
  less than or equal to 200", and a check the gateway has no text for "Input is not valid here".
  A `loc` stops before a key the caller named, such as a field a model forbids.
- **The identity provider's endpoints must be `https`.** A configuration that names its
  authorization, token or key set endpoint without `https`, with a port that is not a number from 0
  to 65535, or as a URL the gateway's HTTP client cannot read, such as one with a control character,
  is refused, and so is the sign-in or the token that needed it: an operator sees a page that says
  the sign-in is unavailable, and an agent's request is answered 503. Before, the gateway sent its
  client secret to, and took signing keys from, whatever URL the configuration named, and sent the
  browser to whatever authorization endpoint it named; a token or key set endpoint its client could
  not read failed the sign-in or the request with a server error. An issuer on loopback `http`, to
  test, may still name endpoints on loopback `http`.
- **An attempt that could not obtain Linear's token is in the audit trail.** The operator's
  attempt at their approval, or an agent's retry, that stopped because the gateway could not get a
  token is recorded as `not_sent`, with its reason, as an attempt Linear refused already was, and
  logged. Before, it left no event and no log line. Every `not_sent` event now also says who made
  the attempt (`attempted_by`), and an attempt whose approval was settled while it waited records
  nothing.
- **An operator's rejection or closing is shown as its own transaction left it.** Before, the page
  read the operation again once the decision was committed; a failure of that read reported an
  error for a decision that stood, and a retry was refused as already decided.
- **A proposal that expires while another replica writes is neither decided nor carried out.** An
  operator's approval or rejection, and the claim that carries an approval out, judge the expiry
  when they run. Before, they judged it by when their transaction began, before it waited for the
  write lock another replica held, so each could take effect up to that wait after the expiry. A
  rejection that late closed the proposal's source case, which its expiry would have let go.
