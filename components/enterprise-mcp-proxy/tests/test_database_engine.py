"""The state database's engine: what its errors say, and how long it waits for a connection."""

from __future__ import annotations

import socket
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError, OperationalError

from proxy.core.decisions import ApprovalDecision
from proxy.identity.persons import CallerIdentity
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.persistence import database_engine
from proxy.persistence import store as store_module
from support import postgres
from support.gateway_helpers import (
    OPERATOR_ID,
    gateway_service,
    gateway_settings,
    proposal_payload,
)

_JUSTIFICATION = "Kept for the audit trail alone"


@pytest.mark.named_runs
def test_a_failed_write_says_nothing_of_the_values_it_was_writing(
    tmp_path: Path, recorded_spans: InMemorySpanExporter
) -> None:
    """Lets the gateway's role lock an operation but not record a decision in it, then rejects a
    proposal.

    Checks the rejection fails where it records the decision, and neither its error, as a log
    prints it, nor a span holds the operator's justification.
    """
    settings = gateway_settings(tmp_path)
    service = gateway_service(settings)
    try:
        approval_id = service.proposals.answer(
            request=CreateLinearIssueRequest(**proposal_payload(run_id="run-refused-write")),
            caller=CallerIdentity(user_id="agent"),
        ).approval_request_id
        request_hash = service.decisions.inspect_approval(approval_id).request_hash
        url = settings.database_url.get_secret_value()
        owner = database_engine(postgres.owner_url(url), pool_size=1)
        try:
            role = owner.dialect.identifier_preparer.quote(make_url(url).username or "")
            with owner.begin() as connection:
                connection.execute(text(f"REVOKE UPDATE ON operations FROM {role}"))
                # A lock needs the right to change one column; the decision changes others.
                connection.execute(text(f"GRANT UPDATE (state) ON operations TO {role}"))
        finally:
            owner.dispose()

        with pytest.raises(DBAPIError) as refused:
            service.decisions.reject(
                approval_request_id=approval_id,
                decision=ApprovalDecision(request_hash=request_hash, justification=_JUSTIFICATION),
                approver_id=OPERATOR_ID,
            )
    finally:
        service.store.close()

    logged = "".join(traceback.format_exception(refused.value))
    assert "UPDATE operations" in logged
    assert _JUSTIFICATION not in logged
    spans = recorded_spans.get_finished_spans()
    assert any(span.name == "governance.reject" and span.events for span in spans)
    recorded = [(span.attributes, [event.attributes for event in span.events]) for span in spans]
    assert _JUSTIFICATION not in repr(recorded)


@contextmanager
def _silent_server() -> Iterator[int]:
    """The port of a server that takes connections and never answers them."""
    server = socket.create_server(("127.0.0.1", 0), backlog=8)
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


def _seconds_to_give_up(url: str) -> float:
    """How long the engine takes to fail a first connection to `url`."""
    engine = database_engine(url, pool_size=1)
    started = time.monotonic()
    try:
        with pytest.raises(OperationalError):
            engine.connect().close()
        return time.monotonic() - started
    finally:
        engine.dispose()


def test_a_database_that_never_answers_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connects to a server that takes the connection and never answers, with the engine's limit
    set to two seconds and none in the URL or the environment. Checks the attempt fails within a
    few seconds, and does not wait the 130 psycopg would."""
    monkeypatch.setattr(store_module, "CONNECT_TIMEOUT_SECONDS", 2, raising=False)
    monkeypatch.delenv("PGCONNECT_TIMEOUT", raising=False)
    with _silent_server() as port:
        waited = _seconds_to_give_up(f"postgresql://proxy:never-sent@127.0.0.1:{port}/proxy")
    assert waited < 15


def test_a_url_sets_its_own_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sets the engine's limit to thirty seconds and the URL's to two, then connects to a server
    that never answers. Checks the URL's limit is the one kept: the attempt fails within a few
    seconds."""
    monkeypatch.setattr(store_module, "CONNECT_TIMEOUT_SECONDS", 30, raising=False)
    with _silent_server() as port:
        waited = _seconds_to_give_up(
            f"postgresql://proxy:never-sent@127.0.0.1:{port}/proxy?connect_timeout=2"
        )
    assert waited < 15


def test_the_environment_sets_its_own_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sets the engine's limit to thirty seconds and `PGCONNECT_TIMEOUT` to two, then connects to a
    server that never answers, with no limit in the URL. Checks the environment's limit is the one
    kept, as psycopg keeps it: the attempt fails within a few seconds."""
    monkeypatch.setattr(store_module, "CONNECT_TIMEOUT_SECONDS", 30, raising=False)
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "2")
    with _silent_server() as port:
        waited = _seconds_to_give_up(f"postgresql://proxy:never-sent@127.0.0.1:{port}/proxy")
    assert waited < 15
