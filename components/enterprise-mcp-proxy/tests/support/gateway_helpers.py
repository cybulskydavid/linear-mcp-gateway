"""What tests of the gateway share: its settings, an agent's client, and an operator's decisions.

Agents present access tokens from the test realm, and operators sign in to the pages through it,
as they do in production. Who approves, when something fails and how often Linear is called stay
in the tests themselves.
"""

from __future__ import annotations

import hashlib
import html
import itertools
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from proxy.core.audit import record_event
from proxy.core.service import ProxyService
from proxy.integrations.linear.errors import LinearIssueNotFound
from proxy.integrations.linear.linear_config import LinearSettings
from proxy.integrations.linear.models import AdapterIssue
from proxy.interfaces.mcp.caller import RUN_ID_META_KEY
from proxy.interfaces.mcp.server import create_mcp_server
from proxy.operations.create_linear_issue.kind import CreateLinearIssue
from proxy.operations.search_linear_issues import SearchLinearIssues
from proxy.persistence import ProxyStore, StoredOperation, database_engine
from proxy.server import build_service, create_app
from proxy.settings import ProxySettings
from support.fake_keycloak import (
    AGENT_ID,
    AGENT_SUBJECT,
    CLIENT_ID,
    CLIENT_SECRET,
    ISSUER,
    OPERATOR_ID,
    OPERATOR_ROLE,
    OPERATOR_SUBJECT,
    PUBLIC_BASE_URL,
    REALM,
    FakeKeycloak,
)
from support.fake_linear import MockLinearAdapter
from support.postgres import database_for, owner_url

__all__ = ["AGENT_ID", "OPERATOR_ID", "REALM", "FakeKeycloak", "MockLinearAdapter"]

TEAM_ID = "6f1b8a2c-3d4e-4f50-8a61-7b8c9d0e1f2a"
ANOTHER_TEAM = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"


def linear_settings(**overrides: Any) -> LinearSettings:
    values: dict[str, Any] = {
        "team_id": TEAM_ID,
        "client_id": "linear-test-client",
        "client_secret": "linear-test-secret",
    }
    return LinearSettings(**{**values, **overrides})


def gateway_settings(tmp_path: Path, **overrides: Any) -> ProxySettings:
    """Settings for a gateway whose state is the test's own database, named by `tmp_path`."""
    values: dict[str, Any] = {
        "public_base_url": PUBLIC_BASE_URL,
        "database_url": database_for(tmp_path),
        "database_pool_size": 5,
        "oauth_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_operator_role": OPERATOR_ROLE,
        "operator_session_secret": "s" * 40,
        "request_state_secret": "r" * 40,
        "approval_ttl_seconds": 300,
        "notify_webhook_url": None,
        "policy_file": None,
        "linear": linear_settings(),
    }
    return ProxySettings(**{**values, **overrides})


def gateway_store(settings: ProxySettings) -> ProxyStore:
    return ProxyStore(settings.database_url.get_secret_value(), pool_size=2)


def gateway_service(
    settings: ProxySettings, store: ProxyStore | None = None, adapter: Any = None
) -> ProxyService:
    """The gateway's rules without a server, over a new store and the mock adapter by default."""
    return build_service(settings, store or gateway_store(settings), adapter or MockLinearAdapter())


def gateway_app(
    settings: ProxySettings,
    *,
    adapter: Any = None,
    realm: FakeKeycloak = REALM,
    notification_transport: httpx2.BaseTransport | None = None,
) -> FastAPI:
    """The gateway, over the mock adapter by default, trusting `realm` for agents and operators."""
    return create_app(
        settings,
        adapter=adapter or MockLinearAdapter(),
        identity_transport=httpx2.MockTransport(realm.handle),
        notification_transport=notification_transport,
    )


def gateway_client(settings: ProxySettings, **app_options: Any) -> TestClient:
    """A plain HTTP client of a gateway that runs while the client is open."""
    return TestClient(gateway_app(settings, **app_options), base_url=PUBLIC_BASE_URL)


def service_of(client: TestClient) -> ProxyService:
    """The service behind a running gateway."""
    return client.app.state.service


def stored(client: TestClient, approval_id: str) -> StoredOperation:
    """The proposal as the gateway has it stored now."""
    proposal = service_of(client).store.get_proposal(approval_id)
    assert proposal is not None, approval_id
    return proposal


def commit(store: ProxyStore, statement: str, *arguments: Any, **named: Any) -> Any:
    """Runs one of the store's statements in a transaction of its own."""
    with store.transaction() as transaction:
        return getattr(transaction, statement)(*arguments, **named)


def add_event(
    store: ProxyStore,
    run_id: str,
    event_type: str = "test.event",
    *,
    caller_id: str = AGENT_ID,
    **details: str,
) -> None:
    """Writes one audit event, past the rules that would normally cause it."""
    with store.transaction() as transaction:
        record_event(transaction, event_type, run_id=run_id, caller_id=caller_id, details=details)


def change_state(settings: ProxySettings, statement: str, **parameters: Any) -> int:
    """Changes the state database behind the gateway's back, as its owner; returns how many rows
    changed."""
    engine = database_engine(owner_url(settings.database_url.get_secret_value()), pool_size=1)
    try:
        with engine.begin() as connection:
            return connection.execute(text(statement), parameters).rowcount
    finally:
        engine.dispose()


def pass_time(settings: ProxySettings, seconds: float) -> None:
    """Lets that many seconds pass for what the gateway waits on: moves each hold on an
    integration, and each notification set aside, that far into the past."""
    engine = database_engine(owner_url(settings.database_url.get_secret_value()), pool_size=1)
    try:
        with engine.begin() as connection:
            for table, column in (
                ("integration_backoff", "retry_at"),
                ("notification_attempts", "next_attempt_at"),
            ):
                connection.execute(
                    text(f"UPDATE {table} SET {column} = {column} - make_interval(secs => :s)"),
                    {"s": seconds},
                )
    finally:
        engine.dispose()


def seconds_held(settings: ProxySettings, integration: str) -> float:
    """How many seconds the database says an integration is held for from now."""
    return read_state(
        settings,
        "SELECT EXTRACT(EPOCH FROM retry_at - now())::float8 FROM integration_backoff "
        "WHERE integration = :integration",
        integration=integration,
    )[0][0]


@contextmanager
def replica_clock_ahead(minutes: float, *modules: str) -> Iterator[None]:
    """Runs with each of these modules reading a clock that many minutes ahead of the database's,
    as a replica's can be."""

    class Ahead(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Ahead:
            return super().now(tz) + timedelta(minutes=minutes)

    with ExitStack() as patched:
        for module in modules:
            patched.enter_context(patch(f"{module}.datetime", Ahead, create=True))
        yield


def read_state(settings: ProxySettings, statement: str, **parameters: Any) -> list[tuple]:
    """Reads the state database behind the gateway's back, as rows of plain tuples."""
    store = gateway_store(settings)
    try:
        with store.engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(statement), parameters)]
    finally:
        store.close()


def approve_in_store(store: ProxyStore, approval_id: str) -> None:
    """Records an approval and executes nothing, as a stop between the two leaves it."""
    proposal = store.get_proposal(approval_id)
    assert proposal is not None
    assert commit(
        store,
        "approve_proposal",
        approval_request_id=approval_id,
        request_hash=proposal.request_hash,
        approver_id=OPERATOR_ID,
        justification="Reviewed it",
    )


# The creation's integration as it is, and under another name: a text that names Linear by itself,
# rather than through the operation's kind, says the wrong service under the second.
INTEGRATIONS = ("Linear", "Tracker")


@contextmanager
def integration_named(name: str) -> Iterator[None]:
    """Has the creation's kind call its integration `name`."""
    with patch.object(CreateLinearIssue, "integration_name", name):
        yield


def naming(text: str, integration: str) -> str:
    """`text`, which names Linear, as it reads when the operation's integration is `integration`."""
    return text.replace("Linear", integration)


def linear_holding(*issues: AdapterIssue) -> Callable[[Any, str], AdapterIssue]:
    """Stands in for an adapter's `get_issue`, over a Linear that has these issues and no others."""

    def get_issue(_adapter: Any, issue_id: str) -> AdapterIssue:
        for issue in issues:
            if issue_id in (issue.issue_id, issue.uuid):
                return issue
        raise LinearIssueNotFound()

    return get_issue


def bearer(token: str) -> dict[str, str]:
    """Returns a bearer `Authorization` header for the given token."""
    return {"Authorization": "Bearer " + token}


def agent_token(subject: str = AGENT_SUBJECT, *, realm: FakeKeycloak = REALM, **claims: Any) -> str:
    """An access token of the test realm for an agent acting as `subject`."""
    return realm.access_token(subject, **claims)


def as_agent(subject: str = AGENT_SUBJECT) -> dict[str, str]:
    """The `Authorization` header of an agent acting as `subject`."""
    return bearer(agent_token(subject))


# Credentials an agent might present that the gateway must refuse, by what is wrong with them.
REFUSED_CREDENTIALS: dict[str, Callable[[], str | None]] = {
    "missing": lambda: None,
    "not-a-token": lambda: "wrong-token",
    "another-audience": lambda: agent_token(aud=["https://elsewhere.example.com/mcp"]),
    "another-key": lambda: agent_token(key=_other_key()),
    "expired": lambda: agent_token(exp=int(time.time()) - 3600),
}


def _other_key() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def challenge(error: str | None = None) -> str:
    """The `WWW-Authenticate` challenge the gateway answers a refused credential with."""
    parameters = [f'error="{error}"'] if error else []
    parameters += [
        'scope="linear-gateway"',
        f'resource_metadata="{PUBLIC_BASE_URL}/.well-known/oauth-protected-resource/mcp"',
    ]
    return "Bearer " + ", ".join(parameters)


def correlation(run_id: str | None = None) -> dict[str, Any]:
    """Request `_meta` carrying run correlation, as a host sends it."""
    meta: dict[str, str] = {}
    if run_id is not None:
        meta[RUN_ID_META_KEY] = run_id
    return {"_meta": meta}


# Answers in one session are told apart by the id alone, so calls made together need their own.
_request_ids = itertools.count(1)


def rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any],
    *,
    error: str | None = None,
) -> dict[str, Any]:
    """Sends one JSON-RPC request and returns its result, or its error when `error` is given.

    Handles both JSON and SSE responses, and carries the session id and negotiated protocol version
    onto the client after `initialize`.
    """
    request_id = next(_request_ids)
    response = client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("application/json"):
        messages = [response.json()]
    else:
        messages = [
            json.loads(line.removeprefix("data: "))
            for line in response.iter_lines()
            if line.startswith("data: ")
        ]
    message = next(message for message in messages if message.get("id") == request_id)
    if error is not None:
        assert error in message["error"]["message"]
        return message["error"]
    assert "error" not in message, message
    if method == "initialize":
        client.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        client.headers["MCP-Protocol-Version"] = message["result"]["protocolVersion"]
    return message["result"]


def raw_rpc(client: TestClient, method: str, params: dict[str, Any]):
    """POST one JSON-RPC message and return the transport response without interpreting it."""
    return client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        follow_redirects=False,
    )


@contextmanager
def agent_client(
    settings: ProxySettings,
    *,
    token: str | None = None,
    subject: str = AGENT_SUBJECT,
    app: Any = None,
) -> Iterator[TestClient]:
    """An agent-authenticated client of `app`, or of a gateway built from `settings`, past the MCP
    handshake, presenting `token`, or an access token for `subject`, as its credential."""
    token = token or agent_token(subject)
    with TestClient(app or gateway_app(settings), base_url=PUBLIC_BASE_URL) as client:
        client.headers.update(
            {
                **bearer(token),
                "Accept": "application/json, text/event-stream",
            }
        )
        _handshake(client)
        yield client
        # Tests that exercise rejection leave a bad or absent credential behind; the guarded
        # mount would refuse the session termination below.
        client.headers.update(bearer(token))
        assert client.delete("/mcp/").status_code == 200


def _handshake(client: TestClient) -> None:
    """Opens a session for the client's credential, which its later requests then carry."""
    rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "proxy-test", "version": "0.1.0"},
        },
    )
    response = client.post(
        "/mcp/",
        json={
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        },
    )
    assert response.status_code == 202


@contextmanager
def session_of(client: TestClient, token: str) -> Iterator[TestClient]:
    """`client` presenting `token`, in a session of its own opened for that credential.

    A session answers only the caller who opened it, so another caller on the same gateway needs
    one. The client's own session and credential are back in place afterwards.
    """
    kept = {name: client.headers[name] for name in ("Authorization", "Mcp-Session-Id")}
    del client.headers["Mcp-Session-Id"]
    client.headers.update(bearer(token))
    _handshake(client)
    try:
        yield client
    finally:
        client.headers.update(bearer(token))
        assert client.delete("/mcp/").status_code == 200
        client.headers.update(kept)


def call_tool(
    client: TestClient,
    name: str,
    arguments: dict[str, Any],
    *,
    error: str | None = None,
) -> dict[str, Any]:
    """Calls a tool and returns its parsed JSON payload, or asserts the expected error text."""
    result = rpc(client, "tools/call", {"name": name, "arguments": arguments})
    content = "\n".join(block["text"] for block in result["content"] if block["type"] == "text")
    if error is not None:
        assert result["isError"] is True
        assert error in content
        return result
    assert not result.get("isError"), content
    return json.loads(content)


# -- The operator, at the pages -------------------------------------------------------------------


def sign_in(
    client: TestClient,
    subject: str = OPERATOR_SUBJECT,
    *,
    realm: FakeKeycloak = REALM,
    **claims: Any,
) -> httpx2.Response:
    """Walks one sign-in as `subject`, from `/operator/login` to the callback, and returns the
    callback. `claims` override what the ID token says."""
    started = client.get("/operator/login", follow_redirects=False)
    assert started.status_code == 303
    claims = {"sub": subject, "preferred_username": subject, **claims}
    code, state = realm.authorize(started.headers["location"], **claims)
    signed_in = client.get(
        "/operator/callback", params={"code": code, "state": state}, follow_redirects=False
    )
    client.operator = subject if signed_in.status_code == 303 else None  # type: ignore[attr-defined]
    return signed_in


def form_fields(page: str) -> dict[str, str]:
    """The hidden fields of the forms on a page: the session's token, and the request's hash."""
    return dict(re.findall(r'name="(csrf|request_hash)" value="([^"]+)"', page))


def _csrf_as(client: TestClient, operator: str) -> str:
    """The form token of `operator`'s session, signing them in first if somebody else is."""
    if getattr(client, "operator", None) != operator:
        assert sign_in(client, operator).status_code == 303
    return form_fields(client.get("/operator").text)["csrf"]


def decide(  # noqa: PLR0913 - each part of a decision is a keyword argument
    client: TestClient,
    approval_id: str,
    operator: str = OPERATOR_SUBJECT,
    *,
    reject: bool = False,
    request_hash: str | None = None,
    justification: str = "Checked against SLA",
) -> httpx2.Response:
    """Posts an operator's decision from the proposal's page, bound to the stored request hash."""
    csrf = _csrf_as(client, operator)
    if request_hash is None:
        proposal = service_of(client).store.get_proposal(approval_id)
        request_hash = proposal.request_hash if proposal is not None else "0" * 64
    return client.post(
        f"/operator/proposals/{approval_id}",
        data={
            "csrf": csrf,
            "decision": "reject" if reject else "approve",
            "request_hash": request_hash,
            "justification": justification,
        },
    )


def reconcile(
    client: TestClient,
    approval_id: str,
    operator: str = OPERATOR_SUBJECT,
    *,
    issue_id: str | None = None,
) -> httpx2.Response:
    """Asks the gateway, from the proposal's page, to settle an operation against its issue: the
    one it gave the operation's id, or the one the operator names."""
    csrf = _csrf_as(client, operator)
    return client.post(
        f"/operator/proposals/{approval_id}/reconcile",
        data={"csrf": csrf, "issue_id": issue_id or ""},
    )


def close(
    client: TestClient,
    approval_id: str,
    operator: str = OPERATOR_SUBJECT,
    *,
    justification: str = "Not in Linear: checked by hand",
) -> httpx2.Response:
    """Ends an operation without an issue, from the proposal's page."""
    csrf = _csrf_as(client, operator)
    return client.post(
        f"/operator/proposals/{approval_id}/close",
        data={"csrf": csrf, "justification": justification},
    )


def shown(page: httpx2.Response) -> str:
    """A page's text as a person reads it, with the escaping undone."""
    return html.unescape(page.text)


def outcome(page: httpx2.Response) -> str:
    """The state a decision's page reports the operation in."""
    found = re.search(r"State: <strong>([a-z_]+)</strong>", page.text)
    assert found is not None, page.text
    return found[1]


def operator_approve(client: TestClient, approval_id: str) -> None:
    """Approves as the operator, which carries the operation out."""
    response = decide(client, approval_id)
    assert response.status_code == 200, response.text


def approve_without_executing(tmp_path: Path, approval_id: str) -> None:
    """Leaves an approval of a running gateway as a stop would: given, and nothing executed.

    The gateway executes an approval as soon as it is given, so this state exists only when a
    stop falls between the two. It is what an agent's retry, or the gateway's restart, picks up.
    """
    store = gateway_store(gateway_settings(tmp_path))
    try:
        approve_in_store(store, approval_id)
    finally:
        store.close()


def with_source(arguments: dict[str, Any]) -> dict[str, Any]:
    """The creation arguments with a source case, if they name none.

    The case follows from the rest of the request: two different proposals answer two incidents,
    and the same proposal repeated answers the same one.
    """
    if "source" in arguments:
        return arguments
    asked = {name: value for name, value in arguments.items() if name != "approval"}
    digest = hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()
    return {**arguments, "source": {"system": "test", "case_id": digest[:16]}}


def proposal_payload(**changes: Any) -> dict[str, Any]:
    """Returns a valid `create_linear_issue` argument set, with a source case of its own unless
    the changes name one."""
    return with_source(
        {
            "run_id": "run-safety",
            "title": "Safety test issue",
            "description": "Verify governed execution",
            "priority": "urgent",
            **changes,
        }
    )


def create_issue(
    client: TestClient, approval_id: str | None = None, *, error: str | None = None, **changes: Any
) -> dict[str, Any]:
    """Calls `create_linear_issue` as the agent: a proposal, or a retry that names its approval."""
    arguments = proposal_payload(**changes)
    if approval_id is not None:
        arguments["approval"] = {"approval_request_id": approval_id}
    return call_tool(client, "create_linear_issue", arguments, error=error)


def propose(client: TestClient, **changes: Any) -> str:
    """Proposes a creation as the agent, and returns the id an operator decides it by."""
    return create_issue(client, **changes)["approval_request_id"]


def catalog_server(tmp_path: Path):
    """Builds the MCP server object directly, for inspecting its catalog without HTTP."""
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    search = SearchLinearIssues(adapter=MockLinearAdapter(), store=service.store)
    return create_mcp_server(service=service, settings=settings, search=search)


def expire_all_proposals(tmp_path: Path) -> None:
    """Backdates every stored operation's expiry to the year 2000."""
    change_state(
        gateway_settings(tmp_path),
        "UPDATE operations SET expires_at = '2000-01-01T00:00:00+00:00'",
    )


SOURCE_CASE = {"system": "sentry", "case_id": "PAY-123@4.2.0"}


def for_source(run_id: str, title: str, source: dict[str, str] = SOURCE_CASE) -> dict[str, Any]:
    """`create_linear_issue` arguments for one run, answering the given source case."""
    return {
        "run_id": run_id,
        "title": title,
        "description": "Checkout fails for every card payment after release 4.2.0.",
        "priority": "high",
        "source": source,
    }


def wait_for_state(client: TestClient, approval_id: str, state: str) -> None:
    """Polls the stored proposal until it reaches `state`, for at most ten seconds."""
    deadline = time.monotonic() + 10
    current = None
    while time.monotonic() < deadline:
        current = stored(client, approval_id).state.value
        if current == state:
            return
        time.sleep(0.05)
    raise AssertionError(f"{approval_id} never reached {state}; last seen {current}")


def until_a_writer_waits(store: ProxyStore) -> None:
    """Returns once a transaction on this database waits for the write lock another one holds."""
    deadline = time.monotonic() + 10
    with store.engine.connect() as connection:
        while time.monotonic() < deadline:
            waiting = connection.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                    "AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            ).scalar_one()
            connection.rollback()
            if waiting:
                return
            time.sleep(0.02)
    raise AssertionError("no transaction waited for the write lock")
