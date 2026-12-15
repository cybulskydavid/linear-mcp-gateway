"""The approval pause as real MCP hosts receive it: delivery through the client, authority with
the operator.

These tests run a real proxy on an ephemeral port and connect with `mcp.Client`, because only the
real client builds the modern-era per-request `_meta` envelope. The proxy is real; only its Linear
adapter is the deterministic mock, so nothing here reaches Linear. The Linear adapter that does
is covered by `test_linear_adapter.py`.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn
from mcp import Client
from sse_starlette.sse import AppStatus

from support.fake_keycloak import REALM
from support.gateway_helpers import agent_token, form_fields, gateway_app, gateway_settings


@asynccontextmanager
async def running_proxy(tmp_path, monkeypatch, *, replica_of=None):
    """Starts a real proxy on an ephemeral port and yields its base URL and an agent's token.

    State and credentials are generated per test. With `replica_of`, the base URL of a proxy
    already running for the test, this one is another replica of that gateway: the same database,
    address and secrets, and its own port. A failing test resumes this generator at the `yield`,
    so the `finally` below shuts the server down either way.
    """
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)
    ready = asyncio.Event()

    class TestServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        public = replica_of or base_url
        app = gateway_app(
            gateway_settings(
                tmp_path,
                public_base_url=public,
                extra_hosts=(f"127.0.0.1:{port}",),
                extra_origins=(base_url,),
            )
        )
        # Bounded, because on Windows a connection the client reset can stay counted against the
        # server for good: the Proactor transport's connection_lost raises ConnectionResetError
        # from `sock.shutdown()` before it detaches from the server, so `Server.wait_closed()`
        # never returns. The bound turns that CPython bug into a short wait instead of a hung
        # test.
        server = TestServer(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=5))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(ready.wait(), timeout=10)
            # The token is issued for this gateway, which is wherever it happened to start.
            yield base_url, agent_token(aud=[f"{public}/mcp"])
        finally:
            server.should_exit = True
            # On timeout `wait_for` cancels the task and awaits the cancellation, so a server
            # that refuses to stop cannot outlive the test either.
            await asyncio.wait_for(task, timeout=15)


_NATIVE_ARGS = {
    "run_id": "run-native",
    "title": "Native approval issue",
    "description": "Exercise the native interim result",
    "priority": "urgent",
    "source": {"system": "pagerduty", "case_id": "NATIVE-1"},
}


@asynccontextmanager
async def _host(base_url, token, *, answer="accept", mode="auto", seen=None, url_elicitation=True):  # noqa: PLR0913 - each option of the host under test
    """A stand-in MCP host: a real client whose elicitation callback answers as a human would.

    With `url_elicitation=False` the client advertises no elicitation capability, which is how
    Claude Code connects. Both clients are context managers, so a failing assertion inside the
    `async with` closes them on the way out.
    """
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import ElicitResult

    async def elicitation(context, params):
        if seen is not None:
            seen.append(params)
        return ElicitResult(action=answer)

    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
        transport = streamable_http_client(f"{base_url}/mcp/", http_client=http)
        callback = elicitation if url_elicitation else None
        async with Client(transport, mode=mode, elicitation_callback=callback) as client:
            yield client


async def _operator_approves(base_url, approval_request_id):
    """Signs in at the operator's pages through the test realm, and approves the proposal there,
    bound to the hash of the request the page showed."""
    async with httpx2.AsyncClient(base_url=base_url) as browser:
        started = await browser.get("/operator/login")
        code, state = REALM.authorize(started.headers["location"])
        callback = await browser.get("/operator/callback", params={"code": code, "state": state})
        assert callback.status_code == 303
        page = f"/operator/proposals/{approval_request_id}"
        fields = form_fields((await browser.get(page)).text)
        response = await browser.post(
            page,
            data={
                **fields,
                "decision": "approve",
                "justification": "Operator reviewed",
            },
        )
        assert response.status_code == 200, response.text


async def _event_types(base_url, token, run_id):
    """Returns the ordered event types recorded on the trace endpoint for a run."""
    async with httpx2.AsyncClient(
        base_url=base_url, headers={"Authorization": "Bearer " + token}
    ) as http:
        events = (await http.get(f"/trace/{run_id}")).json()["events"]
        return [event["event_type"] for event in events]


def _text(result):
    """Joins the text blocks of a tool result into a single string."""
    return "\n".join(block.text for block in result.content if block.type == "text")


def test_catalog_carries_a_freshness_hint_a_modern_client_can_use(tmp_path, monkeypatch):
    """Lists tools from a `2026-07-28` host and checks the result is marked cacheable and private.

    Unset, these fields default to `ttlMs: 0`, so a catalog that never changes while the process
    runs is re-read on every connection. The policy read keeps that default on purpose, because it
    is audited and a cached read is an audit event that never happened.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            async with _host(base_url, token) as host:
                assert host.protocol_version == "2026-07-28"
                catalog = await host.list_tools()
                policy = await host.read_resource("support://policies/ticket_routing.md")

            assert catalog.ttl_ms > 0
            assert catalog.cache_scope == "private"
            assert policy.ttl_ms == 0

    asyncio.run(run())


@pytest.mark.named_runs
def test_native_first_call_delivers_url_elicitation_without_side_effect(tmp_path, monkeypatch):
    """Calls `create_linear_issue` from a host whose elicitation callback accepts.

    Checks exactly one `url`-mode elicitation arrives pointing at the pending-approval page, that
    the call still comes back an error saying the operator has not decided, and that no execution
    event was recorded.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            seen = []
            async with _host(base_url, token, seen=seen) as host:
                assert host.protocol_version == "2026-07-28"
                result = await host.call_tool("create_linear_issue", _NATIVE_ARGS)

            assert len(seen) == 1 and seen[0].mode == "url"
            assert re.search(r"/approvals/[0-9a-f-]{36}/pending$", seen[0].url)
            # The client said yes; the operator has not. Nothing may have been created.
            assert result.is_error and "operator has not decided yet" in _text(result)
            events = await _event_types(base_url, token, "run-native")
            assert "tool.create_linear_issue.executed" not in events

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["decline", "cancel"])
@pytest.mark.named_runs
def test_native_client_can_abandon_but_never_authorize(tmp_path, monkeypatch, answer):
    """Answers the elicitation with `decline` and with `cancel`.

    Both must report the call was dismissed at the client and leave no execution event.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            async with _host(base_url, token, answer=answer) as host:
                result = await host.call_tool("create_linear_issue", _NATIVE_ARGS)
            assert result.is_error and "dismissed at the client" in _text(result)
            events = await _event_types(base_url, token, "run-native")
            assert "tool.create_linear_issue.executed" not in events

    asyncio.run(run())


@pytest.mark.named_runs
def test_native_retry_executes_only_after_operator_decision(tmp_path, monkeypatch):
    """Takes the approval id from the elicitation URL, has the operator approve, then retries.

    Checks the retry succeeds, that a further call for the same incident with a changed title is
    pointed at the operation that created its issue rather than proposed again, and that only one
    execution event was recorded for the run.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            seen = []
            async with _host(base_url, token, seen=seen) as host:
                first = await host.call_tool("create_linear_issue", _NATIVE_ARGS)
                assert first.is_error
                approval_id = re.search(r"/approvals/([0-9a-f-]{36})/pending$", seen[0].url).group(
                    1
                )

                await _operator_approves(base_url, approval_id)

                done = await host.call_tool("create_linear_issue", _NATIVE_ARGS)
                assert not done.is_error, _text(done)
                assert json.loads(_text(done))["status"] == "ok"

                # Tampering after approval: a changed title is another request, for an incident
                # that already has its issue. It is pointed at that one, and nothing is created.
                tampered = await host.call_tool(
                    "create_linear_issue", {**_NATIVE_ARGS, "title": "Tampered approval title"}
                )
                answer = json.loads(_text(tampered))
                assert not tampered.is_error and answer["status"] == "existing_case"
                assert answer["approval_request_id"] == approval_id

            events = await _event_types(base_url, token, "run-native")
            assert events.count("tool.create_linear_issue.executed") == 1

    asyncio.run(run())


@pytest.mark.named_runs
def test_a_paused_call_resumes_on_another_replica(tmp_path, monkeypatch):
    """Pauses a call on one replica, has the operator approve, and brings the client's state back
    to another replica of the same gateway, as a load balancer or a restart would.

    Checks the other replica opens the state the first one sealed and creates the issue, once,
    and that it refuses the same state from another person.
    """
    from mcp.shared.exceptions import MCPError
    from mcp.types import ElicitResult

    async def run():
        async with (
            running_proxy(tmp_path, monkeypatch) as (first, token),
            running_proxy(tmp_path, monkeypatch, replica_of=first) as (second, _),
        ):
            async with _host(first, token) as host:
                paused = await host.session.call_tool(
                    "create_linear_issue", _NATIVE_ARGS, allow_input_required=True
                )
            ((key, pause),) = paused.input_requests.items()
            approval_id = re.search(r"/approvals/([0-9a-f-]{36})/pending$", pause.params.url)[1]
            await _operator_approves(first, approval_id)
            resumed = {
                "input_responses": {key: ElicitResult(action="accept")},
                "request_state": paused.request_state,
            }

            someone_else = agent_token("someone-else", aud=[f"{first}/mcp"])
            async with _host(second, someone_else) as host:
                with pytest.raises(MCPError, match="Invalid or expired requestState"):
                    await host.call_tool("create_linear_issue", _NATIVE_ARGS, **resumed)
            async with _host(second, token) as host:
                done = await host.call_tool("create_linear_issue", _NATIVE_ARGS, **resumed)
            assert not done.is_error, _text(done)
            assert json.loads(_text(done))["status"] == "ok"
            events = await _event_types(second, token, "run-native")
            assert events.count("tool.create_linear_issue.executed") == 1

    asyncio.run(run())


@pytest.mark.named_runs
def test_modern_host_without_url_elicitation_receives_application_level_status(
    tmp_path, monkeypatch
):
    """Calls the tool from a modern-era host that advertises no elicitation capability, approves
    out of band, retries with the approval reference, then reads the run from `GET /trace`.

    The era alone does not decide delivery: this is how Claude Code connects.

    A native interim result would be rejected by such a client, stranding the proposal with no
    reference to retry, so the pause has to arrive as data and the retry as an approval reference.
    Checks one execution, carried out by the gateway when the operator approved, and that every
    event an MCP call caused records `2026-07-28` while the operator's decision and the execution
    it triggered record no version.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            async with _host(base_url, token, url_elicitation=False) as host:
                assert host.protocol_version == "2026-07-28"
                first = await host.call_tool("create_linear_issue", _NATIVE_ARGS)
                assert not first.is_error, _text(first)
                pending = json.loads(_text(first))
                assert pending["status"] == "input_required" and pending["adapter_called"] is False

                await _operator_approves(base_url, pending["approval_request_id"])

                done = await host.call_tool(
                    "create_linear_issue",
                    {
                        **_NATIVE_ARGS,
                        "approval": {"approval_request_id": pending["approval_request_id"]},
                    },
                )
                assert not done.is_error, _text(done)
                assert json.loads(_text(done))["status"] == "ok"
                assert json.loads(_text(done))["idempotent_replay"] is True

            async with httpx2.AsyncClient(base_url=base_url) as http:
                audit = await http.get(
                    "/trace/run-native", headers={"Authorization": f"Bearer {token}"}
                )
                assert audit.status_code == 200, audit.text
                events = audit.json()["events"]

            executions = [event["event_type"] for event in events]
            assert executions.count("tool.create_linear_issue.executed") == 1
            versions = {
                event["event_type"]: event["details"].get("protocol_version") for event in events
            }
            assert versions.pop("tool.create_linear_issue.approved") is None
            assert versions.pop("tool.create_linear_issue.executed") is None
            assert set(versions.values()) == {"2026-07-28"}

    asyncio.run(run())


@pytest.mark.named_runs
def test_legacy_era_host_still_receives_application_level_status(tmp_path, monkeypatch):
    """Calls the tool from a legacy-era host and checks the pause arrives as a successful result
    carrying `input_required`.

    A handshake-era host cannot receive the native result; it must not get a server error.
    """

    async def run():
        async with running_proxy(tmp_path, monkeypatch) as (base_url, token):
            async with _host(base_url, token, mode="legacy") as host:
                assert host.protocol_version != "2026-07-28"
                result = await host.call_tool("create_linear_issue", _NATIVE_ARGS)
            assert not result.is_error, _text(result)
            body = json.loads(_text(result))
            assert body["status"] == "input_required" and body["adapter_called"] is False

    asyncio.run(run())
