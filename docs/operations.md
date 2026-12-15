# Operations

How to deploy, configure and run the gateway. [`README.md`](../README.md) says what it is for.
[`architecture.md`](architecture.md) explains why it behaves this way.

- [Deploy the gateway](#deploy-the-gateway) and [configure it](#configuration)
- [Linear](#linear) and [the identity provider](#the-identity-provider)
- [Connect an MCP host](#connect-an-mcp-host)
- [Approving a creation](#approving-a-creation)
- [Notifying the on-call operator](#notifying-the-on-call-operator)
- [The routing policy](#the-routing-policy)
- [The state database](#the-state-database): upgrades, backup and restore
- [Observe a run](#observe-a-run) and [measure the decisions](#measure-the-decisions)
- [Develop locally](#develop-locally)

## Deploy the gateway

The gateway is one container image. Each release is published as
`ghcr.io/cybulskydavid/enterprise-mcp-proxy:<version>`, with an attestation of the workflow and
commit that built it. Ask the registry once which image the version's tag names, have `gh` check
that the release workflow built that image from the version's own tag, and from then on name the
image by its digest: in every command below, and in the replicas' configuration. A tag can be
served from a local cache, or name another image later; a digest names only the image that was
checked.

```shell
unset image  # an earlier release's would survive a failed check below
version='<version>'  # the release to deploy, such as 1.0.0
repository=ghcr.io/cybulskydavid/enterprise-mcp-proxy
digest="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$repository:$version")"
gh attestation verify "oci://$repository@$digest" \
  --repo cybulskydavid/linear-mcp-gateway \
  --signer-workflow cybulskydavid/linear-mcp-gateway/.github/workflows/release.yml \
  --source-ref "refs/tags/v$version" &&
  image="$repository@$digest"
```

`$image` is set only when `gh` verifies the attestation, also in a shell where an earlier
deployment set it. If it is not set, run nothing below: not `check`, not `migrate`, and no
replica. An image another release built, or one built anywhere but the release workflow, fails
this check.

`imagetools` is part of Docker's buildx plugin. Without it, take the digest the pull recorded,
`docker pull "$repository:$version"` and then
`digest="$(docker inspect --format '{{index .RepoDigests 0}}' "$repository:$version")"` and
`digest="${digest#*@}"`, and run the same `unset image` and `gh attestation verify`.

If the registry refuses the image, the package is still private: GitHub makes a package private
when it is first published, until its owner makes it public. Until then, sign in to `ghcr.io` with
`docker login` and a token that may read packages. The package also holds `candidate-<commit>`
tags: the release workflow pushes each build under one before it attests it. Deploy only a
version's tag.

To build the image yourself from
[`components/enterprise-mcp-proxy/Dockerfile`](../components/enterprise-mcp-proxy/Dockerfile),
name it with a tag of your own:

```shell
image=enterprise-mcp-proxy:1.0.0
docker build -f components/enterprise-mcp-proxy/Dockerfile -t "$image" .
```

It needs:
- **PostgreSQL** for all of its state. It has been tested with PostgreSQL 17. Any number of replicas
  share one database, and nothing is kept in the container. It needs
  [two roles](#the-state-database): one that owns the schema and migrates it, and one the gateway
  runs as.
- **An OpenID Connect provider**, such as a Keycloak realm. Agents' MCP hosts get OAuth access
  tokens from it, and operators sign in to the gateway's pages through it.
- **A Linear OAuth application** with client credentials tokens, and the team it creates issues in.
- **HTTPS in front of it,** at an address of its own with no path, such as
  `https://gateway.example.com`. That address is `MCP_PUBLIC_BASE_URL`.

**Each release** is rolled out from one image. First ask it whether it changes the schema:

```shell
docker run --rm -e MCP_DATABASE_URL "$image" python -m proxy.admin check
```

`check` signs in as the gateway's role and prints what it found. Read what it prints: it fails
for more than one reason, and only one of them calls for a migration.

- **`The state database is up to date.`** The database is at the release's revision: replace the
  replicas one at a time, as step 2 below.
- **`Not ready: The state database is at revision ...; this gateway needs revision ...`**, or
  **`Not ready: The state database has no schema; ...`** on a first deployment, each followed by the
  `migrate` command to run first. The database needs migrating: take steps 1 and 2 below. On an
  upgrade, **the replicas of the earlier version have to be stopped first**, every one of them. A
  replica checks the revision only when it starts, so one still running would go on writing what
  its own revision knew: a run it starts after `0002` is never entered in the table of runs, so the
  new replicas refuse it, and a proposal it stores after `0003` has no issue id.
- **Any other answer** does not mean the release brings a migration. Fix what it names, then run
  `check` again:
  - `Not done:` and an error of the database's driver, such as `OperationalError`: `check` got no
    answer about the schema. The database was not reached, or it refused the role: correct
    `MCP_DATABASE_URL`, the network or the role. A `Not done:` that names `MCP_DATABASE_URL` says
    what is wrong with the setting.
  - `which this gateway's image does not hold`: the database is at a revision this release does
    not know, such as one a later version migrated it to. `migrate` refuses it too; the message
    says what to do.
  - `can change or delete the audit trail`, or `The trigger that keeps ... append-only is missing`:
    the audit trail is not protected as it has to be. The message says what fixes it, and
    [the state database](#the-state-database) explains the roles and the triggers.

The steps:

1. Bring the schema up to date with a one-off job, such as a Kubernetes `Job` or a pre-deploy
   hook. It takes a lock, so two jobs started together run one after the other.

   ```shell
   docker run --rm -e MCP_MIGRATION_DATABASE_URL -e MCP_DATABASE_URL "$image" \
     python -m proxy.admin migrate
   ```

   Only this job gets the owner's URL; never give it to a replica.

2. Start or replace the replicas, with the [configuration](#configuration) below. A replica only
   checks the schema: on a database that is not at its revision it refuses to start, and names the
   command that fixes it.

Every replica serves the MCP endpoint, the operator's pages and the background work. Two replicas
never send the same notification or resume the same approval twice: those are coordinated in the
database.

**Routing between replicas.** A `2026-07-28` host may send each request to any replica. A call it
resumes after the operator's decision brings back state the first replica sealed, which any
replica opens, and a restarted one too, as long as they all have the same
`MCP_REQUEST_STATE_SECRET`. Changing the secret refuses state sealed before: a host refused calls
again, and the call finds its operation in the database. A handshake-era host (through
`2025-11-25`) holds a session in the replica that answered its `initialize`, so its later requests
must reach that replica: route them by the `Mcp-Session-Id` header the replica's answer set, as
HAProxy's `stick on req.hdr(Mcp-Session-Id)` with `stick store-response res.hdr(Mcp-Session-Id)`
does. Elsewhere such a host is answered `404` and has to open a new session, and a restart closes
every session the replica held.

**Health.** `GET /health` answers `200` while the process runs, with no credential; it does not call
Linear or the database. The image's own health check uses it.

**Stopping.** A stop waits for requests in flight, including a creation in Linear. Its timeouts bound
each step of a request, not the call: 5 seconds to connect, and 20 seconds for each wait to send or
receive, so a response that keeps arriving slowly can take longer. A call may also make more than
one request: it fetches a new app token first when the one it holds is due, and after Linear
refuses the token it fetches another and sends again. A healthy Linear answers within a second;
give the container a stop grace period of 2 minutes or more. Docker's default is 10 seconds. A
creation the stop cuts off is left `executing` for an operator to reconcile, and the case's issue
id keeps any later attempt from creating a second issue.

Check that a replica answers:

```shell
curl -s https://gateway.example.com/health
curl -s https://gateway.example.com/.well-known/oauth-protected-resource/mcp
```

`/meta` and the MCP endpoint answer `401` without an access token.

## Configuration

Settings are read from the environment and validated at startup. A missing value, a nonpositive
limit or two equal secrets stop the gateway rather than fall back to a default.

| Variable | Required | Meaning |
|---|---|---|
| `MCP_PUBLIC_BASE_URL` | yes | the address people and MCP hosts open the gateway at, `https://` with no path |
| `MCP_DATABASE_URL` | yes | the state database as the [gateway's role](#the-state-database), `postgresql://user:password@host:5432/database` (or `postgres://`); percent-encode a password's `@`, `:`, `/`, `%` and the like, as `p%40ss` for `p@ss`. An attempt to connect gives up after 10 seconds unless the URL sets its own, as `?connect_timeout=30`, or `PGCONNECT_TIMEOUT` does |
| `MCP_DATABASE_POOL_SIZE` | no | connections each replica keeps open (`10`) |
| `MCP_OAUTH_ISSUER` | yes | the realm MCP hosts get access tokens from, `https://<host>/realms/<realm>` |
| `MCP_OAUTH_SCOPE` | no | the scope an access token must carry (`linear-gateway`) |
| `MCP_OIDC_ISSUER` | no | the realm operators sign in with, if not the agents' |
| `MCP_OIDC_CLIENT_ID`, `MCP_OIDC_CLIENT_SECRET` | yes | the gateway's confidential client in that realm |
| `MCP_OIDC_ROLE_CLAIM` | no | where an operator's ID token and an agent's access token list roles (`realm_access.roles`) |
| `MCP_OIDC_OPERATOR_ROLE` | no | the role that lets a person decide, and that no agent's access token may carry (`linear-gateway-operator`) |
| `MCP_OPERATOR_SESSION_SECRET` | yes | signs operator sessions; 32 characters or more, the same on every replica |
| `MCP_OPERATOR_SESSION_SECONDS` | no | how long a sign-in lasts (`3600`) |
| `MCP_REQUEST_STATE_SECRET` | yes | seals the state an MCP host brings back when it resumes a paused call; 32 characters or more, the same on every replica |
| `LINEAR_TEAM_ID` | yes | the one team issues are created in, as a canonical UUID |
| `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET` | yes | the gateway's own [Linear application](#linear) |
| `MCP_APPROVAL_TTL_SECONDS` | no | how long a proposal, and a decision on it, stays valid (`600`) |
| `MCP_TOOL_CALLS_PER_MINUTE` | no | tool calls and resource reads per minute per caller, in a burst or spread, across replicas (`60`) |
| `MCP_NOTIFY_WEBHOOK_URL` | no | an incoming webhook [told about](#notifying-the-on-call-operator) operations waiting on an operator |
| `MCP_POLICY_FILE` | no | your [routing rules](#the-routing-policy), in place of the built-in ones |
| `MCP_EXTRA_HOSTS` | no | comma-separated further `Host` names the MCP endpoint answers to, such as a cluster-internal one |
| `MCP_EXTRA_ORIGINS` | no | comma-separated further `Origin` values the MCP endpoint accepts |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | no | where to send spans over OTLP; unset, no spans leave the gateway |

The database URL, the client secrets, the session and request-state secrets and the webhook URL are
credentials. Keep
them in your platform's secret store, and out of any environment an MCP host or a model can read.
No error message or log line repeats them.

**The tool-call budget belongs to the caller,** the person or service account an access token names,
and every replica spends from the same one. A resource read spends from it too. A call or a read
over budget returns an error that says how long to wait. It does nothing and is not audited.

## Linear

The gateway acts in Linear as an application of its own, never as a person:

1. In Linear's workspace settings, in the API section, create an OAuth application and turn on
   client credentials tokens for it.
2. On the application's page, limit its team access to the team the gateway creates issues in.
   Its tokens otherwise reach every public team.
3. Set `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET` and `LINEAR_TEAM_ID`.

The gateway then obtains a client-credentials token for the scopes `read,issues:create` and no
more. Issues are created by the application, and keep working when the person who set it up leaves.
Tokens last thirty days. The gateway renews one a day early, and once more if Linear refuses it.
Rotating the application's secret, or changing its scopes, revokes the tokens it holds.

**Check the team before relying on it.** Linear does not document what a second creation with the
same issue id does, and reconciliation depends on Linear keeping that id. With the `LINEAR_*`
variables for a test team in the environment, run:

```shell
docker run --rm -e LINEAR_TEAM_ID -e LINEAR_CLIENT_ID -e LINEAR_CLIENT_SECRET "$image" \
  python -m proxy.linear_check --create-test-issue
```

It creates one issue, named as safe to delete, looks it up, and sends the same creation again. Each
finding is `CONFIRMED`, `MISMATCH` or `UNRESOLVED`, and the exit status is 0, 1 or 3 for the worst
of them. The second creation is confirmed only if Linear returns the first issue, or refuses the
request because that id is taken. A timeout, a refused credential or any other refusal says nothing
about how it treats the id, even when only one issue exists afterwards. That is unresolved, and the
report shows Linear's message. So is an answer about a missing issue in words the gateway does not
know: it expects `Entity not found`, and takes anything else for a failed lookup.

Linear's refusal of a taken id names no id: it is `conflict on insert of Issue`, of type
`invalid input`, and the check counts exactly that wording as the id being taken. Linear also
reformats the markdown it stores, with `*` bullets, extra blank lines and bare URLs turned into
links; reconciliation and the check compare descriptions with that formatting set aside.

**What a real team showed, on 2026-12-06.** Run against a sandbox team, the check confirmed every
finding: Linear kept the issue id the gateway gave it, a lookup by that id found the issue, a
made-up id was answered with `Entity not found`, and a second creation with the same id was refused
with `conflict on insert of Issue`, leaving one issue. One run on one team, not a contract: run the
check again on the team you deploy against.

## The identity provider

Agents and operators are people of one realm, by default, and they hold disjoint roles: an account
with the operator role cannot act as an agent. That is what keeps a person from approving their own
agent's proposal. These steps are for Keycloak.

The gateway reads the realm's configuration from `<issuer>/.well-known/openid-configuration`, and
refuses one whose authorization, token or key set endpoint is not an `https` URL its HTTP client
can read, with a port from 0 to 65535: the token endpoint receives the client secret, and the key
set says which tokens to trust. An operator then sees a page that says the sign-in is unavailable,
and why, and an agent's request is answered 503. Only an issuer on loopback `http`, which the
settings allow to test, may name endpoints on loopback `http`.

**For operators.** The gateway signs operators in with the authorization code flow and PKCE, and
trusts an ID token only after checking its signature against the realm's published keys, its issuer
and audience, its expiry, and the nonce of the sign-in it started.

1. Create a client, for example `linear-gateway`. Turn on **Client authentication** and the
   **Standard flow**. Set **Valid redirect URIs** to `<MCP_PUBLIC_BASE_URL>/operator/callback`,
   and under **Advanced**, set the PKCE method to `S256`. Copy the secret from **Credentials** into
   `MCP_OIDC_CLIENT_SECRET`.
2. Create the realm role `linear-gateway-operator` and grant it to the people on call, directly
   or through a group.
3. Put realm roles in the ID token, which Keycloak does not do by default. In the client's
   dedicated scope, add a **User Realm Role** mapper with the token claim name
   `realm_access.roles`, **Multivalued** and **Add to ID token** on.

A decision is filed under the person's realm and subject, `oidc:<realm>#<sub>`, which survives
renames, with their username beside it for people reading the trail. Signing out ends the gateway
session only, not the Keycloak session. Taking the role away stops new sign-ins at once; a session
already open lasts until `MCP_OPERATOR_SESSION_SECONDS` runs out. The session cookie is marked
`Secure` because the gateway is served over HTTPS.

**For agents.** MCP hosts authenticate with access tokens from the realm, as the MCP authorization
specification describes. The gateway:
- serves protected resource metadata at `/.well-known/oauth-protected-resource/mcp` (and at the
  root), naming the realm and the scope;
- answers a request without a valid token with `401` and a challenge pointing there;
- accepts only tokens the realm signed for the gateway's own resource,
  `<MCP_PUBLIC_BASE_URL>/mcp`, carrying the scope `linear-gateway`;
- answers a token for that resource without the scope with `403` and `error="insufficient_scope"`;
- answers with `403` a token whose holder has the operator role, and one that lists no roles.

1. Create a client scope `linear-gateway` with **Include in token scope** on, and an **Audience**
   mapper whose included custom audience is `<MCP_PUBLIC_BASE_URL>/mcp`, added to the access token.
   The scope brings the audience with it, so a token without the scope gets `401`. Add a **User
   Realm Role** mapper to the scope too, with the token claim name `realm_access.roles`,
   **Multivalued** and **Add to access token** on, so the gateway sees who holds the operator role.
2. Register each MCP host as a client: a public one (**Client authentication** off) with the
   **Standard flow** and PKCE method `S256`. Add the scope to it as a default or optional client
   scope. For Claude Code, the redirect URI is `http://localhost:<port>/callback`.

A caller is the token's realm and subject, `oauth:<realm>#<sub>`: the person who authorized the
host, or the service account of a client that has no person. The tool-call budget, the audit trail
and the proposals are theirs, across every host they use, and operators see who proposed what.
Access can be withdrawn in the realm for one person or one host. A token already issued works until
it expires, which is five minutes by Keycloak's default.

**When the realm's keys change.** The gateway fetches them again every ten minutes, so a key the
realm has withdrawn is trusted for no longer than that. If the realm cannot be reached, the last
keys are used until they are an hour old, and then requests get `503` until it answers. The same
holds for operator sign-in.

**Nobody approves their own agent's proposal.** Comparing the two sides' subjects cannot promise
this: a realm may give one person a different subject in each client, as pairwise subject
identifiers do (OpenID Connect Core, section 8). Roles can, so the gateway refuses with `403` every
agent's access token whose holder has the operator role, and every one that lists no roles, since
that one cannot show it. Keycloak gives every account it creates `default-roles-<realm>`, so a
token lists at least that; an account imported without roles lists none until it is given one.
Someone on call who also uses an MCP host needs a second account without the role for it. Whoever
holds both can approve what the other one's agent proposed, so grant the role to named people and
review who holds two accounts. A token issued before the role was granted works until it expires.

As a second line, where agents and operators share a realm, the gateway also compares the names. A
person it recognises on both sides can reject the proposal, and another operator has to approve
it. With operators in another realm (`MCP_OIDC_ISSUER`), neither holds: that realm's operator role
is not in the agents' tokens.

## Connect an MCP host

A host that supports MCP authorization finds the realm through the gateway's metadata. It also
needs the client id you registered, because Keycloak refuses anonymous dynamic registration unless
its **Trusted Hosts** policy is relaxed. In Claude Code:

```shell
claude mcp add --transport http --client-id claude-code --callback-port 8181 \
  linear-gateway https://gateway.example.com/mcp
```

For Codex CLI, add the following to `~/.codex/config.toml`, then run `codex mcp login
linear-gateway`:

```toml
[mcp_servers.linear-gateway]
url = "https://gateway.example.com/mcp"
scopes = ["linear-gateway"]

[mcp_servers.linear-gateway.oauth]
client_id = "claude-code"
callback_url = "http://127.0.0.1:8181/callback"
callback_port = 8181
```

If Codex's token refresh fails with `invalid_scope`, assign `offline_access` as an **Optional**
scope of the client.

Then ask the host to escalate an incident with the `incident_escalation` prompt. The agent calls
`read_policy` once, which starts its run and returns the `run_id` it names on every later call, and
searches for related issues. It then proposes one `create_linear_issue`, naming the incident as
`source`, which pauses for an operator. A call naming a run the gateway did not start for that
agent is refused with `Unknown run_id`.

The OAuth flow has been checked against Keycloak 26.8 with the MCP Python SDK's own OAuth client,
not yet with Claude Code or Codex.

## Approving a creation

Creating an issue always pauses before any side effect. The first `create_linear_issue` call
stores a proposal and returns `status: input_required`, with an `approval_request_id` and an
`expires_at`. A client that supports URL-mode elicitation receives the same pause as a link instead.
Nothing has been created at this point.

**Deciding.** An operator opens `<MCP_PUBLIC_BASE_URL>/operator` in a browser and signs in with
their organization account. The queue lists what is waiting, a page at a time. Its first page also
starts two more lists, each with pages of its own: the approvals not carried out yet, which can be
withdrawn, and the operations whose outcome nobody knows. A proposal's page shows its exact text and
the team the issue would be created in, and the operator approves or rejects it with a
justification. The gateway refuses text with control and private-use characters, characters that
reorder text, and characters that display nothing, except where writing uses them, such as a
variation selector in an emoji or a joiner in Persian. A code point Unicode had not assigned in the
gateway's version still passes, and a page shows it as the browser's fonts do, usually an empty box.
A proposal stored before that rule shows each character it refuses as its code point, marked, and
can be rejected but not approved; an approval of one given before is not carried out. A proposal for
its source case without those characters takes the case over, as from an expired proposal; rejecting
the old one closes the case, as any rejection does. The page then shows the result in Linear, or why
there is none. If the outcome is unknown, the same page settles it.

Nobody has to watch the queue: with a webhook configured, the gateway
[tells whoever is on call](#notifying-the-on-call-operator) when a proposal is waiting.

**What rejection does.** It records the refusal under the rejecting operator, with their reason,
and it is final for that exact request. Every retry of it returns `status: rejected` with
`rejected_by` and `justification`, and it never executes. A changed request is a new proposal,
**unless it names the same source case.** A rejection closes the case: every later proposal for it
gets `existing_case` with the reason, whatever else it changes, and the agent is told so. If the
incident gets worse after that, a person has to act on it, or the reporting system opens a new case.

**What approval does.** It records the decision against a hash of the exact request: title,
description, priority, `run_id`, source case and team. The gateway then creates the issue at once,
and the answer to the approval is the outcome:
- `completed`, with the issue;
- `unknown`, when Linear's answer was lost or refused, with the reconciliation step;
- `executing`, when something else holds the operation;
- `expired`, when the proposal ran out while the approval waited for Linear;
- `approved`, when Linear could not be called or refused the gateway's credential. Nothing was
  created, and the gateway keeps trying.

The operator learns the result from their own decision, whether or not the agent ever comes
back.

**Who resumes.** Nobody has to. The agent's host may repeat the same `create_linear_issue` call
with `approval: {"approval_request_id": "..."}`, or the native way for a URL-elicitation client,
and it gets the stored issue back. The gateway and a retry claim the operation with the same
conditional update, so the issue is created once whichever comes first, on whichever replica.

An approval that nothing has executed, because a stop cut it off or Linear could not be called, is
carried out by the gateway itself: when a replica starts, and every 30 seconds while the approval
is valid. Only a creation Linear certainly did not act on is tried again: the gateway could not
obtain a token, the connection was refused or did not open in time, or Linear refused the gateway's
credential, which it checks first. Each such attempt, the operator's at their approval, an agent's
retry or the gateway's own, is in the audit trail as `not_sent`, with the reason (`not_reached`,
`credential_refused` or `rate_limited`) and `attempted_by` (`agent` for an agent's retry, `gateway`
otherwise, as `executed_by` is for an execution), and, once that is committed, in the log. An
attempt held back while a rate limit or a refused credential holds Linear records nothing, as it
asked nobody; nor does a pass that finds Linear cannot be called, which logs it, or an attempt whose
approval an operator or another execution settled, or that expired, while it waited, which is told
the operation changed. Any other failure leaves the outcome `unknown`, and an operator reconciles
it.

An approval is refused, with the reason, if the gateway would not carry it out: it was proposed for
another team than this gateway now serves, or it holds text the gateway now refuses from agents,
stored before a rule refused it. A rejection is always possible.

**When Linear's rate limit is reached,** the approval stands and the trail says `not_sent`. No
replica calls Linear to create an issue before the time it asked for has passed, or a minute if it
did not say, and at most an hour. Only Linear's own documented refusal counts, status `429` with
the code `RATELIMITED`. Any other `429` leaves the outcome `unknown`.

A refused credential is tried less and less often, after one minute at first and at most every
fifteen. In between no replica asks Linear: agents repeating their call are refused, and an approval
given meanwhile is recorded and waits. Fix the credential and deploy again: a starting replica
forgets the refusals and carries out what is still approved.

**A search waits too.** While a rate limit or a refused credential holds Linear,
`search_linear_issues` does not ask it, and the agent is told why nothing was searched. A rate
limit or a refused credential that a search meets holds creations and searches alike, as one that
a creation met does, and a search Linear answers resets the count of refusals. A search
that could not reach Linear holds nothing and can be repeated at once. A search that was not made
records nothing under the run; the gateway's log says why.

**Reconciling and closing do not wait.** Each is an operator's own request with one lookup in
Linear, so it asks Linear even while a rate limit or a refused credential holds it, and an outcome
can be settled without waiting. A refusal it meets changes neither the hold nor the operation: the
page says the issue could not be verified, the operation stays blocked, and the operator tries
again later.

**Until when.** A decision is valid until the proposal's `expires_at`. That is
`MCP_APPROVAL_TTL_SECONDS` (600 by default) after the proposal was first made, not after the
decision. Each decision can be used once.
- A proposal that expires undecided cannot be approved.
- An approval that a stop or an unreachable Linear kept from executing until the proposal expired
  is never executed: the gateway does not act on a stale decision.

In both cases, repeating the request without the old reference makes a fresh proposal, which
needs a fresh decision. The expired one stays readable under its own id, with the text and hash the
operator saw and any decision on it, and nothing can be done with it any more.

An approval that nothing has executed yet can be withdrawn on its page. Since approval executes at
once, that is only one a stop cut off, one waiting for Linear, or one given before the gateway
refused part of its text, which it never carries out. A withdrawn approval counts as a rejection:
the gateway stops trying it, and the proposal's source case is closed, as by any rejection.

**Retries.**

- A repeat of a request that is approved and not carried out yet, without the approval reference,
  returns `status: approved`. Nobody has to approve it again.
- An identical retry after the creation returns the stored result, marked
  `idempotent_replay: true`. No second issue is created.
- Any changed argument makes a different request. The existing approval refuses it, and it needs a
  proposal of its own.
- A new `run_id` also makes a different request, but the case in the reporting system decides
  whether it is a new proposal. Every call names that case as `source`, for example
  `"source": {"system": "sentry", "case_id": "PAY-123@4.2.0"}`. While an operation for that case is
  pending, executing, unknown or done, any other proposal for the same case returns
  `status: existing_case`. That status points at the operation, and at its issue once there is
  one. Nothing new is proposed. A proposal that expires before it is carried out, approved or
  not, lets the case go. Once the case has a new proposal, the earlier one can no longer be carried
  out, even if a clock is set back.
- A creation whose outcome is unknown (`unknown`), or that was interrupted mid-call (`executing`),
  stays blocked. Retries are refused and nothing is created again. Every creation gives its
  issue an id derived from its source case, so **Reconcile** on the operation's page looks the
  issue up by that id. If Linear has it, the operation is closed against it. Reconciliation never
  creates an issue. People may have edited it meanwhile. That does not stop it from being the same
  issue: the differences from what was approved are shown and recorded. An issue moved to another
  team cannot be read by the gateway, so move it back first.
- An issue with another id never settles an operation, also when the operator names it on the page
  and it looks exactly alike. Everything but the id can be copied.
- When there is no issue to settle against, an operator ends the operation on its page with a
  justification. That is for a call that was cut off before it was sent. The gateway allows it
  five minutes after it sent the call, and only if Linear finds no issue under the operation's id.
  Linear also does not find an issue the gateway may not see, so look in Linear yourself first. The
  gateway then does not try the request again. Its source case is free again, and a new proposal
  for it needs a new decision.
- Closing does not recall a request a paused replica already holds. If one sends it later, Linear
  creates at most one issue for the case: every operation for the case gives its issue the same
  id, and Linear refuses a second creation with it. The closed operation's trail then ends with
  `sent_after_closing`, naming the issue if the request created one. That issue is the case's:
  when the case's next operation finds the id taken, its outcome is `unknown`, and reconciling it
  finds that issue and shows how it differs from what was approved.

## Notifying the on-call operator

Set `MCP_NOTIFY_WEBHOOK_URL` to an incoming webhook, and the gateway posts to it whenever an
operation waits on an operator:
- a proposal awaits a decision;
- an approval is still not carried out two minutes after it was given, for example because Linear
  could not be called, or because it holds text the gateway now refuses and never carries out. The
  post names every reason it may have, and its page says whether the text is why. If it has
  expired by then, the post says it never will be;
- an outcome needs reconciling, because Linear's answer was lost or a stop cut the call off. A
  cut-off call is reported once it has been unfinished for five minutes.

Each post is `{"text": "..."}`, which Slack incoming webhooks, Mattermost and Google Chat accept as
is. It names the proposal, the deadline where there is one, and the operator page that acts on it.
An operation of a kind this gateway does not carry out is told as such, with its kind's name: this
gateway neither decides, carries out nor settles it, and does not try it again. If it is an
approval that has expired, the post says it never will be carried out, as for any other. Such a
post is recorded, and postponed when refused, apart from the one a gateway that carries out the
kind sends: that gateway still tells the operator what to do, whatever became of the other post.

**What it leaves out.** Nothing the agent wrote reaches the channel: no title, description or
source case. There, that text could mention everyone or show a link that is not what it says.
The operator reads it after signing in.

**Delivery.** Every 30 seconds one replica reads what waits on an operator from the stored state,
rather than sending at each change; the others skip that round. So a change made just before a
crash is still reported, and so is a call a stop cut off, which no change announces. A post is
recorded once the receiver accepts it, and is not sent again, even after a restart. A failed post is
logged without the URL, which holds the webhook's credential. If the receiver failed, nothing else
is sent until the next check. If it refused that one message (a `400` or `422`, say), the message
alone waits, a minute at first and at most an hour, and the others go on. A crash between a post and
its record sends it twice. After a start, the checks begin once the approvals a stop cut off have
been carried out, so those are not reported as stuck.

## The routing policy

Agents read the policy before they propose an issue. To use your own rules for when to escalate,
write them as Markdown, up to 32 KiB, mount the file into the container read-only, and set
`MCP_POLICY_FILE` to its path inside the container.

The file replaces only those rules. The gateway always adds how a creation is approved, because
that describes what it enforces whatever the text says.

Every read returns the policy's `version`, a digest of its text, and the audit trail records it. So
a run can be matched to the rules it followed, when you keep the file under version control. The
file is read at startup, and one that cannot be used stops the gateway. Give every replica the same
file.

## The state database

PostgreSQL holds every proposal, decision, result and audit event, the tool-call budgets, and the
hold on Linear after a refusal. Give the gateway a database of its own, and two roles in it:

- **The owner** creates and changes the schema. Only the `migrate` job signs in as it, with
  `MCP_MIGRATION_DATABASE_URL`.
- **The gateway's role** is what every replica signs in as, with `MCP_DATABASE_URL`. It owns
  nothing, and on `run_events` and `past_proposals` it may only read and add.

```sql
CREATE ROLE gateway_owner LOGIN PASSWORD '...';
CREATE DATABASE gateway OWNER gateway_owner;
CREATE ROLE gateway LOGIN PASSWORD '...';
```

`migrate` grants the gateway's role what it needs on every table, so run it again after anything
that loses grants. A replica refuses to start as a role that could change or delete the audit
trail: a superuser, the owner, a member of the owner, or a role granted `UPDATE`, `DELETE` or
`TRUNCATE` on an audit table. A gateway that ran as the owner before keeps that role as the owner
and creates a second one for the replicas.

**Audit triggers.** A trigger on each of the two tables refuses `UPDATE`, `DELETE` and `TRUNCATE`
in every session, the owner's and a replication session included. They stop an accident, not the
database's administrators: the owner and a superuser can disable or drop them, and `ALTER TABLE` and
`DROP TABLE`, which no such trigger sees, can rewrite or remove the trail. Restrict who holds those.

A replica refuses a database where a trigger is missing or does not fire always. A restore of data
only with `pg_restore --disable-triggers` leaves both so: it enables them again the ordinary way.
Unless the database was just restored, find out who changed it, and then set the triggers up again
as the schema's owner:

```sql
CREATE OR REPLACE FUNCTION refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS
'BEGIN RAISE EXCEPTION ''% is append-only: % is refused'', TG_TABLE_NAME, TG_OP
USING ERRCODE = ''restrict_violation''; END';
CREATE OR REPLACE TRIGGER run_events_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
ON run_events FOR EACH STATEMENT EXECUTE FUNCTION refuse_audit_change();
ALTER TABLE run_events ENABLE ALWAYS TRIGGER run_events_append_only;
CREATE OR REPLACE TRIGGER past_proposals_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
ON past_proposals FOR EACH STATEMENT EXECUTE FUNCTION refuse_audit_change();
ALTER TABLE past_proposals ENABLE ALWAYS TRIGGER past_proposals_append_only;
```

`python -m proxy.admin` administers it, from the gateway's own image. It reads `MCP_DATABASE_URL`,
and to migrate also `MCP_MIGRATION_DATABASE_URL`, and nothing else:

| Command | What it does |
|---|---|
| `migrate` | brings the schema to this version's revision; run once per release, before the replicas |
| `check` | exits with an error unless the schema is at this version's revision, the gateway's role cannot change the audit trail and both audit triggers fire always |
| `retire-open-proposals` | after a restore, sets aside everything that could still execute |

A command's connection gives up after 10 seconds, as a replica's does, unless its URL sets
`connect_timeout` or the environment `PGCONNECT_TIMEOUT`.

An error the database reports, to a command or to a replica, names the statement, its SQLSTATE and
the table, column or constraint the database named. It never repeats the values the statement
carried or the database's own message, which can quote them: the database's own log has that
message, if the database logs errors. An error in connecting, such as a password refused, keeps its
words: they name the host and the user, never the password.

**Upgrades.** When `check` with the new image says the database needs migrating, stop every
replica of the earlier version, run `migrate` with the new image, then start the new replicas; when
it succeeds, roll them one at a time. Its other failures have fixes of their own: [Deploy the
gateway](#deploy-the-gateway) says what each one means. No replica of an earlier version may
write while or after the schema
changes. A revision is one transaction, so a migration that fails changes nothing and can be run
again. A replica refuses a
database at a revision it does not know, older or newer. To roll back to an earlier image, restore
the backup taken before the upgrade: the schema is not migrated down. An image refuses a database
at a revision it does not hold, at start, in `check` and in `migrate`, and `migrate` then changes
nothing. A later version's migration is the usual cause, but a revision from another branch, or
one written by hand, is refused the same way: the image cannot tell them apart, so its message
gives the way back only for the case a later version migrated the database.

**Backups** are the database's own: take them with `pg_dump`, or keep the base backups and WAL
archive for point-in-time recovery that your PostgreSQL service offers. A logical dump of a running
gateway is consistent, because `pg_dump` reads one snapshot.

```shell
pg_dump --format=custom --file=gateway-$(date +%F).dump "$MCP_MIGRATION_DATABASE_URL"
```

**A restored database authorizes nothing.** It does not know what was decided or executed after the
backup, so an approval in it may already have created its issue. Before any replica starts on it,
set every open proposal and approval aside:

```shell
docker run --rm -e MCP_MIGRATION_DATABASE_URL -e MCP_DATABASE_URL "$image" \
  python -m proxy.admin migrate    # grants the gateway's role, if the restore did not
docker run --rm -e MCP_DATABASE_URL "$image" \
  python -m proxy.admin check      # fails if the restore left an audit trigger out
docker run --rm -e MCP_DATABASE_URL "$image" \
  python -m proxy.admin retire-open-proposals
```

`migrate` does not recreate a trigger the restore left out: the revision is already recorded, so
`check` fails, and the answer is to restore the backup again in full.

Set-aside proposals can still be read under their own ids, and nothing decides or executes them
again, whatever the clock says. The command fails, and says so, if anything that could execute is
left. Issues created since the backup are in Linear and not in the restored state, so check Linear
before proposing them again. Keep the database you replaced: it is the evidence for that interval.

A restore with replicas still running against the database is not safe: stop them, restore, run
`retire-open-proposals`, then start them.

## Observe a run

**The audit trail in Jaeger.**
- Every audit event is also a span named `audit <event type>`, such as
  `audit tool.create_linear_issue.approved`. It sits in the trace of the request that caused it,
  carrying the event's details as `audit.*` attributes: who proposed and approved, the
  justification, the issue.
- To see one run's whole trail across its requests, search the `enterprise-mcp-proxy` service by
  the tag `mcp.run_id=<run id>`.
- To see every decision, search by operation `audit tool.create_linear_issue.approved` (or
  `.rejected`).
- Keep the collector's storage as private as the database: the spans carry operators'
  justifications. The development stack's Jaeger keeps spans in memory only, so they are gone
  when it restarts.

The database stays the record. `GET /trace/{run_id}`, with the access token of the agent that ran
it, returns the run's events a page at a time, including any a collector dropped. No MCP tool
returns them.

Spans go to an OpenTelemetry collector when `OTEL_EXPORTER_OTLP_ENDPOINT` (or
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) is set, and nowhere otherwise. The standard `OTEL_*` variables
configure the exporter. In Jaeger, select the `enterprise-mcp-proxy` service and open a tool trace.
Each request to Linear's GraphQL endpoint has a `linear.graphql Search`, `linear.graphql Issue`, or
`linear.graphql Create` span with the fixed GraphQL document and the HTTP status when received.
Retries have their own span. Requests for a Linear app token, identity provider discovery, signing
keys, operator token exchange, and notification webhooks have separate spans too. Request variables,
bodies, credentials, and webhook URLs stay out of these outbound spans. For the text used in a
Linear search, read `details.query` in the matching `tool.search_linear_issues` audit event.

## Measure the decisions

Signed in, an operator opens **How decisions went** from the queue, or
`<MCP_PUBLIC_BASE_URL>/operator/summary?days=30`, for the proposals made in the last 7, 30 or 90
days. Each kind of operation has a report of its own, under its title; today there is one,
**Creating Linear issues**:

| Line | Meaning |
|---|---|
| Proposals | proposals made in the window |
| Approved, Rejected | decisions taken on them |
| Still open, Expired undecided | still waiting, and lapsed with no decision |
| Rejected of decided | the share of decided proposals an operator had to turn down |
| Time to decide, median and 90th percentile | time from proposal to decision |
| Duplicates prevented | runs whose proposal was not made because its source case already had an operation, each counted once however often it asked |
| Issues created | proposals that ended in an issue |

A decision and an issue count with the proposal they belong to. The times start at the proposal,
not at the alert behind it, which the gateway never sees. The page says from when its window
starts and when the report was read; it counts everything the database held then, including what
a replica whose clock runs ahead dated later.

## Oversight: what the deployer does

The gateway gives the means for part of a deployer's obligations under the AI Act, where the
agents behind it are high-risk systems. [The table in the architecture](architecture.md#ai-act-what-the-gateway-supports)
says which, and which articles. The rest is this list, for whoever runs the gateway.

**Choose the operators.** Grant `linear-gateway-operator` to named people who know the systems the
agents touch and have the authority to say no, and train them in the operator pages
([Approving a creation](#approving-a-creation)). Until 2.0.0 the role lets its holder decide every
operation, so it is one decision for all of them. Review who holds it, and who holds an agent's
account as well.

**Keep the evidence.** The trail is in the state database, and the gateway never prunes it. Keep it,
its backups and the spans in the collector for the period your use requires: under Articles 19 and
26 of the AI Act, at least six months, unless other law says otherwise. The spans carry operators'
justifications, so the collector's store is held like the database.

Until 2.0.0 nothing keeps sensitive data out of the trail: search queries, proposals, justifications
and the names operators sign in with are kept as they were sent, and cannot be erased from it later
([Known gaps](architecture.md#known-gaps)). Ask the agents' owners and the operators to leave
personal data and secrets out of them, and keep the database, its backups and the collector as
private as what they hold.

**Watch what the agents do.** Notifications say what waits on an operator. [Measure the
decisions](#measure-the-decisions) shows how often operators turn proposals down and how long they
take. `GET /trace/{run_id}` gives one run's trail. A rise in rejections is the first sign that an
agent is being used outside what it was set up for.

**Halt an agent.** The gateway has no switch for this, by decision: an agent changes nothing in
Linear without an operator's approval of that one operation. To stop one:

1. In the realm, disable the agent's account, or the host's client, so the realm issues it no more
   tokens. A token already issued is accepted until it expires, five minutes by Keycloak's default.
   Until then the agent can search and propose, and a retry carries out any operation an operator
   has already approved: disabling the account does not stop an approval already given.
2. Reject its waiting proposals in the queue, and withdraw any approval not carried out yet. Only
   then does the agent create nothing more.
3. To stop every agent at once, stop the gateway's replicas. Nothing reaches Linear without it. An
   approval not carried out yet is carried out when a replica starts, if it is still valid then;
   withdraw it first if it should not be.

## Develop locally

[`dev/compose.yaml`](../dev/compose.yaml) runs everything on this machine, bound to loopback:
PostgreSQL, the migration job, a Keycloak realm for agents and operators, and the gateway. It is for
development only. Linear is real, so use a sandbox team.

```shell
cp dev/.env.example dev/.env    # then fill in every value
docker compose -f dev/compose.yaml up --build -d --wait
```

Keycloak imports the [local realm](../dev/keycloak/linear-local-realm.json) on its first start, with
two people whose password is `DEV_USER_PASSWORD`: `developer`, who uses an MCP host, and
`operator`, who holds the operator role. The gateway is at `http://127.0.0.1:8000`, its operator
pages at `http://127.0.0.1:8000/operator`, and Keycloak's admin console at
`http://127.0.0.1:8080`, where `admin` signs in with `KC_LOCAL_PASSWORD`.

Point an MCP host at `http://127.0.0.1:8000/mcp` with the client id `claude-code` and the callback
`http://localhost:8181/callback` (or `http://127.0.0.1:8181/callback`), and sign in as `developer`.
To decide, sign in to the operator pages as `operator`.

`--profile observability`, with `OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318` in `dev/.env`,
adds Jaeger at `http://127.0.0.1:16686`. `docker compose -f dev/compose.yaml down` stops the stack
and keeps its volumes; `down --volumes` removes the database and the realm as well.

The test suite needs a PostgreSQL server it can create databases on. `dev/compose.tests.yaml`
starts a throwaway one where the suite looks first, and needs no `dev/.env`:

```shell
docker compose -f dev/compose.tests.yaml up -d
uv run --frozen pytest
```

Set `MCP_TEST_DATABASE_URL` to use another server.
