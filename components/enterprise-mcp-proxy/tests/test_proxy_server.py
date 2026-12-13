"""How the application is put together, and its HTTP contract: routes, credentials and limits."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import anyio.to_thread
import httpx2
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount

import proxy.server
from proxy import __version__
from proxy.interfaces.mcp.server import ADAPTER_CONCURRENCY
from proxy.interfaces.operator_web.views import UNFINISHED_LISTS
from proxy.server import MAX_REQUEST_BODY_BYTES
from support.gateway_helpers import (
    REFUSED_CREDENTIALS,
    TEAM_ID,
    agent_client,
    agent_token,
    approve_without_executing,
    bearer,
    call_tool,
    challenge,
    create_issue,
    gateway_client,
    gateway_settings,
    propose,
    raw_rpc,
    rpc,
)

_UNAUTHENTICATED_CALLS = [
    ("tools/call", {"name": "read_policy", "arguments": {"run_id": "run-x"}}),
    (
        "tools/call",
        {
            "name": "search_linear_issues",
            "arguments": {"run_id": "run-x", "query": "outage"},
        },
    ),
    (
        "tools/call",
        {
            "name": "create_linear_issue",
            "arguments": {
                "run_id": "run-x",
                "title": "P1 escalation for auth outage",
                "description": "Authentication failures impacting enterprise tenants.",
                "priority": "urgent",
            },
        },
    ),
    ("resources/read", {"uri": "support://policies/ticket_routing.md"}),
    ("prompts/get", {"name": "incident_escalation", "arguments": {"incident": "outage"}}),
]


@pytest.mark.parametrize("method, params", _UNAUTHENTICATED_CALLS)
def test_handlers_authenticate_without_the_mount_guard(
    unguarded_client: TestClient, method: str, params: dict[str, Any]
) -> None:
    """Calls each tool, the policy resource and the prompt with no credential on the unguarded app.

    Each must be refused by the handler with `missing authorization header` and return no policy
    text. Every primitive checks the credential itself; the mount guard is defence in depth.
    """
    response = raw_rpc(unguarded_client, method, params)

    # The mount is open in this fixture, so a rejection can only have come from the handler.
    assert response.status_code == 200, response.text
    assert "missing authorization header" in response.text
    assert "Ticket routing policy" not in response.text


def test_unguarded_mount_is_genuinely_open(unguarded_client: TestClient) -> None:
    """Lists tools on the unguarded app without a credential and checks the call succeeds.

    Without this, the test above would still pass if the mount rejected everything.
    """
    result = rpc(unguarded_client, "tools/list", {})

    assert "create_linear_issue" in {tool["name"] for tool in result["tools"]}


def test_only_mcp_and_operational_endpoints_are_exposed(client: TestClient) -> None:
    """Checks health, meta and trace answer over REST while the tools and resources do not.

    Direct REST paths for the primitives return 404; they are reachable only over MCP, where
    `tools/list` advertises exactly the three expected tools. The audit trail is not one of them,
    and calling it by its former name finds no tool.
    """
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/meta").json()["linear_team_id"] == TEAM_ID
    assert client.get("/trace/run-empty").json()["events"] == []
    assert client.get("/resources/support/policies/ticket_routing.md").status_code == 404
    assert client.post("/tools/search_linear_issues").status_code == 404
    assert client.post("/tools/create_linear_issue").status_code == 404
    tools = rpc(client, "tools/list", {})["tools"]
    assert {tool["name"] for tool in tools} == {
        "read_policy",
        "search_linear_issues",
        "create_linear_issue",
    }
    call_tool(client, "read_audit_trail", {"run_id": "run-empty"}, error="read_audit_trail")


# The routes anybody may reach without a credential, and why each may be.
_PUBLIC_ROUTES = {
    # Says only that the process runs.
    ("GET", "/health"),
    # The same text for any well-formed id; it tells a person where to decide, and decides nothing.
    ("GET", "/approvals/{approval_request_id}/pending"),
    # Where an MCP host learns who issues the tokens this gateway accepts (RFC 9728).
    ("GET", "/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    # The operator's sign-in: it starts at the identity provider, and ends only with the state
    # this browser was handed.
    ("GET", "/operator/login"),
    ("GET", "/operator/callback"),
}
_SAMPLE_PARAMETERS = {
    "approval_request_id": "00000000-0000-4000-8000-000000000001",
    "run_id": "run-x",
    "which": UNFINISHED_LISTS[0],
}


def _refused(response: httpx2.Response) -> bool:
    """Whether a request without a credential was turned away: refused, or sent to sign in."""
    sent_to_sign_in = response.status_code in (302, 303, 307) and response.headers[
        "location"
    ].startswith("/operator/login")
    return response.status_code in (401, 403) or sent_to_sign_in


def test_every_route_but_the_public_ones_turns_away_a_caller_without_a_credential(
    tmp_path: Path,
) -> None:
    """Walks every route the application serves, and the MCP mount, with no credential and no
    session; a form carries the fields it needs, so validation cannot be what refuses it.

    Checks each route not listed as public refuses or sends the caller to sign in, so a route
    added without a guard fails here until somebody decides it may be public. Also checks the
    public list names no route that is gone, and that the framework's documentation and schema
    are not served.
    """
    form = {"csrf": "x", "decision": "approve", "request_hash": "0", "justification": "x"}
    served, answered = set(), []
    with gateway_client(gateway_settings(tmp_path)) as client:
        for route in client.app.routes:
            if isinstance(route, Mount):
                response = client.post(route.path + "/", json={})
                assert response.status_code == 401, (route.path, response.status_code)
                continue
            if not isinstance(route, APIRoute):
                continue
            path = route.path_format.format(**_SAMPLE_PARAMETERS)
            for method in route.methods - {"HEAD"}:
                served.add((method, route.path))
                if (method, route.path) in _PUBLIC_ROUTES:
                    continue
                response = client.request(method, path, data=form, follow_redirects=False)
                if not _refused(response):
                    answered.append((method, route.path, response.status_code))
        for path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, path

    assert answered == []
    assert served >= _PUBLIC_ROUTES


def test_missing_auth_returns_401(tmp_path: Path) -> None:
    """Requests `/meta` with no `Authorization` header and expects 401 with a challenge that names
    the scope and where to learn who issues tokens, but no error."""
    with gateway_client(gateway_settings(tmp_path)) as client:
        response = client.get("/meta")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == challenge()


@pytest.mark.named_runs
def test_an_agent_credential_opens_no_operator_page(client: TestClient) -> None:
    """Asks for a proposal's operator page, and posts a decision on it, with the agent's own
    valid token.

    Neither is served: the pages know only a signed-in operator's session, so both lead to the
    sign-in, and nothing is recorded. There is no other way for a credential to decide.
    """
    approval_id = create_issue(client)["approval_request_id"]
    page = f"/operator/proposals/{approval_id}"

    shown = client.get(page, follow_redirects=False)
    posted = client.post(
        page,
        data={"csrf": "x", "decision": "approve", "request_hash": "0", "justification": "Mine"},
        follow_redirects=False,
    )

    assert shown.status_code == 303 and shown.headers["location"] == f"/operator/login?next={page}"
    assert posted.status_code == 303 and posted.headers["location"] == "/operator/login"
    assert client.get(f"/approvals/{approval_id}").status_code == 404


def test_mcp_accepts_a_configured_host_and_rejects_an_untrusted_one(tmp_path: Path) -> None:
    """Configures a deployment host name, then sends the same `initialize` twice, once with that
    `Host` header and once with an unrelated one, and expects 200 then 421.

    Also checks the name is not accepted by default: it reaches the allowlist through settings,
    the way a Compose file supplies its own service name.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "compose-smoke-test", "version": "0.1.0"},
        },
    }
    headers = {
        **bearer(agent_token()),
        "Accept": "application/json, text/event-stream",
    }
    with gateway_client(gateway_settings(tmp_path)) as client:
        unconfigured = client.post(
            "/mcp/",
            json=payload,
            headers={**headers, "Host": "proxy:8000"},
        )

    with gateway_client(gateway_settings(tmp_path, extra_hosts=("proxy:8000",))) as client:
        allowed = client.post(
            "/mcp/",
            json=payload,
            headers={**headers, "Host": "proxy:8000"},
        )
        denied = client.post(
            "/mcp/",
            json=payload,
            headers={**headers, "Host": "untrusted.example:8000"},
        )

    assert unconfigured.status_code == 421
    assert allowed.status_code == 200
    assert denied.status_code == 421


@pytest.mark.parametrize("credential", ["empty", *sorted(set(REFUSED_CREDENTIALS) - {"missing"})])
def test_unverified_credentials_are_rejected_by_rest_and_mcp(
    client: TestClient,
    credential: str,
) -> None:
    """Replaces the credential with an empty one, and with each kind of token the gateway must
    refuse.

    Both the REST and MCP surfaces must answer 401 with `error="invalid_token"`, since an
    unusable token is not an authorization failure.
    """
    token = "" if credential == "empty" else REFUSED_CREDENTIALS[credential]()
    client.headers.update(bearer(token))
    # RFC 6750: an unusable token is `invalid_token`, which is 401, not 403.
    rest = client.get("/meta")
    assert rest.status_code == 401
    assert rest.headers["WWW-Authenticate"] == challenge("invalid_token")
    response = raw_rpc(
        client,
        "tools/call",
        {"name": "read_policy", "arguments": {"run_id": "run-aud"}},
    )
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == challenge("invalid_token")


@pytest.mark.parametrize(
    "method, params",
    [
        ("initialize", {}),
        ("tools/list", {}),
        ("resources/list", {}),
        ("prompts/list", {}),
        ("prompts/get", {"name": "incident_escalation", "arguments": {"incident": "outage"}}),
    ],
)
def test_mcp_mount_requires_a_credential(
    client: TestClient, method: str, params: dict[str, Any]
) -> None:
    """Sends `initialize`, the three list calls and `prompts/get` with no credential.

    Each gets 401 with a challenge carrying no error and reveals no tool names. Handshake and
    catalog discovery answer before any handler, so the mount must gate them.
    """
    del client.headers["Authorization"]
    response = raw_rpc(client, method, params)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == challenge()
    assert "create_linear_issue" not in response.text


@pytest.mark.parametrize(
    "path, agent",
    [("/operator/proposals/00000000-0000-4000-8000-000000000000", False), ("/mcp/", True)],
)
def test_oversized_bodies_are_refused_before_any_handler_reads_them(
    tmp_path: Path, path: str, agent: bool
):
    """Posts a body one byte over the gateway's limit and expects 413, for a declared
    `Content-Length` and for a streamed body that declares none.

    The operator's form gets no session: FastAPI reads a form before the route can check one, so
    the limit has to stand in front of the routes. The MCP mount refuses a missing credential
    before reading anything, so it is exercised with the agent's.
    """
    oversized = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if agent:
        headers |= bearer(agent_token())
    with gateway_client(gateway_settings(tmp_path)) as client:
        declared = client.post(path, content=oversized, headers=headers)
        chunks = iter([oversized[:1024], oversized[1024:]])
        streamed = client.post(path, content=chunks, headers=headers)

    assert declared.status_code == 413
    assert streamed.status_code == 413


@pytest.mark.named_runs
def test_only_calls_that_can_reach_linear_take_the_adapter_limiter(
    client, monkeypatch, tmp_path: Path
) -> None:
    """Records every hop to a worker thread while the agent reads the policy, searches, proposes a
    creation and carries out an approved one.

    The search and the execution, the two calls that can wait on Linear, run under the adapter
    limiter; the policy read and the proposal stay on the shared pool. A slow Linear can therefore
    exhaust only the adapter's threads, never the pool the operator's endpoints and the audit writes
    use, and cannot keep a proposal from being made.
    """
    hops: list[tuple[str, Any]] = []
    run_sync = anyio.to_thread.run_sync

    async def recording_run_sync(func, *args, limiter=None, **kwargs):
        target = getattr(func, "func", func)
        hops.append((getattr(target, "__name__", repr(target)), limiter))
        return await run_sync(func, *args, limiter=limiter, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", recording_run_sync)
    call_tool(client, "read_policy", {"run_id": "run-pool"})
    call_tool(client, "search_linear_issues", {"run_id": "run-pool", "query": "checkout"})
    approval_id = propose(client)
    proposing = [name for name, limiter in hops if limiter is not None]
    approve_without_executing(tmp_path, approval_id)
    assert create_issue(client, approval_id)["status"] == "ok"

    limited = {name: limiter for name, limiter in hops if limiter is not None}
    assert proposing == ["search_linear_issues"]
    assert set(limited) == {"search_linear_issues", "execute"}
    assert {limiter.total_tokens for limiter in limited.values()} == {ADAPTER_CONCURRENCY}
    assert ("read_policy", None) in hops


def test_legacy_sessions_are_capped_without_disturbing_open_ones(
    tmp_path: Path, monkeypatch
) -> None:
    """Caps the gateway at two handshake-era sessions and opens a third.

    Checks the third handshake is a 503 while the first session still answers.
    """
    monkeypatch.setattr(proxy.server, "MAX_LEGACY_SESSIONS", 2)
    with agent_client(gateway_settings(tmp_path)) as client:
        initialize = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "proxy-test", "version": "0.1.0"},
        }
        session = client.headers.pop("Mcp-Session-Id")
        assert raw_rpc(client, "initialize", initialize).status_code == 200
        assert raw_rpc(client, "initialize", initialize).status_code == 503
        client.headers["Mcp-Session-Id"] = session

        assert rpc(client, "tools/list", {})["tools"]


def test_one_release_number_names_the_package_the_api_and_the_mcp_server(tmp_path: Path) -> None:
    """Reads the release from `pyproject.toml`, and asks a running gateway for its HTTP API's
    description and for the server information an MCP handshake returns.

    Checks the installed package and both answers give that number, so a release changes it in one
    place.
    """
    manifest = Path(__file__).parents[1] / "pyproject.toml"
    declared = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["version"]
    assert __version__ == declared
    with gateway_client(gateway_settings(tmp_path)) as client:
        assert client.app.openapi()["info"]["version"] == declared
        client.headers.update(bearer(agent_token()))
        client.headers["Accept"] = "application/json, text/event-stream"
        opened = rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "proxy-test", "version": "0.1.0"},
            },
        )
        assert client.delete("/mcp/").status_code == 200
    assert opened["serverInfo"]["version"] == declared
