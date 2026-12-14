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
_WRONG_PASSWORD = "not-the-roles-password"


def _refused_rejection(tmp_path: Path, *changes: str) -> DBAPIError:
    """The error of a rejection made after the schema's owner ran `changes`, in which `{role}` is
    the gateway's role."""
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
                for change in changes:
                    connection.execute(text(change.format(role=role)))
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
    return refused.value


def _logged(error: BaseException) -> str:
    """The error as a log prints it, with the error it was raised from."""
    return "".join(traceback.format_exception(error))


def _recorded(spans: InMemorySpanExporter) -> str:
    """The attributes of every finished span and of its events, the rejection's among them."""
    finished = spans.get_finished_spans()
    assert any(span.name == "governance.reject" and span.events for span in finished)
    recorded = [(span.attributes, [event.attributes for event in span.events]) for span in finished]
    return repr(recorded)


@pytest.mark.named_runs
def test_a_failed_write_says_nothing_of_the_values_it_was_writing(
    tmp_path: Path, recorded_spans: InMemorySpanExporter
) -> None:
    """Lets the gateway's role lock an operation but not record a decision in it, then rejects a
    proposal.

    Checks the rejection fails where it records the decision, and neither its error, as a log
    prints it, nor a span holds the operator's justification.
    """
    refused = _refused_rejection(
        tmp_path,
        "REVOKE UPDATE ON operations FROM {role}",
        # A lock needs the right to change one column; the decision changes others.
        "GRANT UPDATE (state) ON operations TO {role}",
    )

    logged = _logged(refused)
    assert "UPDATE operations" in logged
    assert _JUSTIFICATION not in logged
    assert _JUSTIFICATION not in _recorded(recorded_spans)


@pytest.mark.named_runs
def test_a_row_the_database_refuses_is_not_repeated(
    tmp_path: Path, recorded_spans: InMemorySpanExporter
) -> None:
    """Adds a constraint no justification meets, then rejects a proposal: the database refuses the
    row, and quotes all of it when it says why.

    Checks neither the error, as a log prints it, nor a span holds the justification, and the
    error still names what was broken: its SQLSTATE, the table and the constraint.
    """
    refused = _refused_rejection(
        tmp_path,
        "ALTER TABLE operations ADD CONSTRAINT no_justification CHECK (justification IS NULL)",
    )

    logged = _logged(refused)
    assert _JUSTIFICATION not in logged
    assert "SQLSTATE 23514, table operations, constraint no_justification" in logged
    assert _JUSTIFICATION not in _recorded(recorded_spans)


def test_a_value_the_database_cannot_read_is_not_repeated(tmp_path: Path) -> None:
    """Has the database read the justification as a UUID, which it cannot, and quotes in its
    message.

    Checks the error, as a log prints it, names the SQLSTATE and not the value, while `diag`
    still holds what the database said, for code that has to read it.
    """
    url = gateway_settings(tmp_path).database_url.get_secret_value()
    engine = database_engine(url, pool_size=1)
    try:
        with pytest.raises(DBAPIError) as refused, engine.connect() as connection:
            connection.execute(text("SELECT CAST(:value AS uuid)"), {"value": _JUSTIFICATION})
    finally:
        engine.dispose()

    logged = _logged(refused.value)
    assert _JUSTIFICATION not in logged
    assert "SQLSTATE 22P02" in logged
    assert _JUSTIFICATION in postgres.said(refused.value)


def test_an_error_psycopg_raises_itself_keeps_its_words(tmp_path: Path) -> None:
    """Signs in as the gateway's role with a password that is not the role's.

    Checks the error keeps psycopg's words, which say why the connection failed and name the
    user, and not the password: `check` shows them to an operator.
    """
    url = make_url(gateway_settings(tmp_path).database_url.get_secret_value())
    wrong = url.set(password=_WRONG_PASSWORD).render_as_string(hide_password=False)
    engine = database_engine(wrong, pool_size=1)
    try:
        with pytest.raises(OperationalError) as refused:
            engine.connect().close()
    finally:
        engine.dispose()

    said = str(refused.value)
    assert f'password authentication failed for user "{url.username}"' in said
    assert _WRONG_PASSWORD not in said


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
