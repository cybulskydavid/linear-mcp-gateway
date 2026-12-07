"""Fixtures shared by the gateway's tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from proxy.governance.runs import Runs
from support import postgres
from support.gateway_helpers import agent_client, catalog_server, gateway_settings, rpc


@pytest.fixture(scope="session", autouse=True)
def database_template() -> Iterator[None]:
    """Migrate the schema once, into the template every test's database is copied from."""
    postgres.create_template()
    yield
    postgres.drop_template()


@pytest.fixture(autouse=True)
def drop_test_databases() -> Iterator[None]:
    """Each test's databases go with it, whoever still holds a connection to them."""
    yield
    postgres.drop_databases()


@pytest.fixture(autouse=True)
def run_ownership(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Holds every test to runs the gateway started for its caller, as production does, unless it
    is marked `named_runs`.

    A marked test names its runs itself, so its audit trails are read back by those names; the
    check is lifted for it alone. `test_runs.py` covers the rule itself.
    """
    if request.node.get_closest_marker("named_runs") is not None:
        monkeypatch.setattr(Runs, "require", lambda self, run_id, caller: None)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """Yields an agent-authenticated client that has completed the MCP handshake."""
    with agent_client(gateway_settings(tmp_path)) as client:
        yield client


@pytest.fixture
def unguarded_client(tmp_path: Path) -> Iterator[TestClient]:
    """The MCP app mounted without `BearerAuthMiddleware`.

    Lets the handler-level credential checks be exercised on their own, so the suite would notice
    if `_resolve_caller` were dropped from a handler and only the transport guard remained.
    Driven at the newest `initialize`-reachable revision; the modern era needs the per-request
    `_meta` envelope, which only the real client builds (see `test_mcp_hosts.py`).
    """
    mcp_server = catalog_server(tmp_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/mcp", mcp_server.streamable_http_app(streamable_http_path="/"))
    with TestClient(app, base_url="http://localhost:8000") as client:
        client.headers.update({"Accept": "application/json, text/event-stream"})
        rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "unguarded-test", "version": "0.1.0"},
            },
        )
        client.post("/mcp/", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        yield client


@pytest.fixture
def recorded_spans():
    """Attach an in-memory exporter to the process tracer provider."""
    pytest.importorskip("opentelemetry.sdk")

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    yield exporter
    processor.shutdown()
