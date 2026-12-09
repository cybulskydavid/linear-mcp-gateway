"""Who a person is to the gateway: the subject their realm gave them, together with that realm."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from proxy.identity.persons import person_name, person_of, same_person
from support.fake_keycloak import ISSUER, REALM, FakeKeycloak
from support.gateway_helpers import (
    AGENT_ID,
    agent_client,
    call_tool,
    create_issue,
    for_source,
    gateway_app,
    gateway_settings,
    operator_approve,
    propose,
    sign_in,
    stored,
)

OTHER_REALM = "https://sso.example.test/realms/other"


def _other_realm() -> FakeKeycloak:
    """A second realm, with a key of its own, that gives out subjects the first also has."""
    return FakeKeycloak(OTHER_REALM, key=rsa.generate_private_key(65537, 2048))


def _gateway(tmp_path: Path, realm: FakeKeycloak, subject: str) -> Any:
    """An agent's client of a gateway trusting `realm`, with a token the realm gave `subject`."""
    settings = gateway_settings(tmp_path, oauth_issuer=realm.issuer)
    app = gateway_app(settings, realm=realm)
    return agent_client(settings, token=realm.access_token(subject), app=app)


@pytest.mark.named_runs
def test_the_same_subject_of_another_realm_is_somebody_else(tmp_path: Path) -> None:
    """Has a person work through the gateway, then changes its realm and keeps the database. In the
    new realm, the same subject belongs to another person.

    Checks they inherit nothing: not the audit trail, not the source case, not the finished
    operation. As an operator of the new realm they may approve the first person's proposal, which
    is not their own.
    """
    subject = str(uuid.uuid4())
    with _gateway(tmp_path, REALM, subject) as client:
        done = propose(client)
        operator_approve(client, done)
        theirs = call_tool(client, "create_linear_issue", for_source("run-case", "Checkout fails"))
        waiting = theirs["approval_request_id"]

    other = _other_realm()
    with _gateway(tmp_path, other, subject) as client:
        assert client.get("/trace/run-safety").json()["events"] == []
        assert create_issue(client)["status"] == "input_required"
        raised = call_tool(client, "create_linear_issue", for_source("run-new", "Payments down"))
        assert raised["status"] == "input_required"

        sign_in(client, subject, realm=other)
        own = client.get(f"/operator/proposals/{raised['approval_request_id']}").text
        assert "made under your own account" in own
        assert (
            "made under your own account" not in client.get(f"/operator/proposals/{waiting}").text
        )


def test_a_session_of_another_realm_is_not_a_session_here(tmp_path: Path) -> None:
    """Signs an operator in, then changes the realm with the same session secret. Checks the cookie
    no longer lets anybody in, since who it names was never vouched for by the new realm."""
    with _gateway(tmp_path, REALM, str(uuid.uuid4())) as client:
        sign_in(client, preferred_username="alice")
        assert "Signed in as alice" in client.get("/operator").text
        cookie = client.cookies["operator_session"]
    with _gateway(tmp_path, _other_realm(), str(uuid.uuid4())) as client:
        client.cookies.set("operator_session", cookie, path="/operator")
        turned_away = client.get("/operator", follow_redirects=False)
    assert turned_away.headers["location"] == "/operator/login?next=/operator"


@pytest.mark.parametrize(
    "subject",
    [str(uuid.UUID(int=7, version=4)), "f:directory:jan#EXT#acme", "https://people.example/#jan"],
)
@pytest.mark.named_runs
def test_a_subject_is_recorded_with_its_realm_whatever_it_spells(
    tmp_path: Path, subject: str
) -> None:
    """Proposes a creation as an agent whose subject is the realm's own text: one from a user
    federation can hold a `#`, or look like an issuer.

    Checks the proposal is recorded under the realm and the subject exactly, and that the same
    person signed in as an operator is told the proposal is their own.
    """
    with _gateway(tmp_path, REALM, subject) as client:
        approval_id = propose(client)
        recorded = stored(client, approval_id).caller_id
        sign_in(client, subject)
        page = client.get(f"/operator/proposals/{approval_id}").text

    assert recorded == f"oauth:{ISSUER}#{subject}"
    assert person_of(recorded) == (ISSUER, subject)
    assert "made under your own account" in page


@pytest.mark.parametrize(
    "one,other,same",
    [
        ("oauth:https://a/r#x", "oidc:https://a/r#x", True),
        ("oauth:https://a/r#x", "oidc:https://b/r#x", False),
        ("oauth:https://a/r#x", "oidc:https://a/r#y", False),
        ("oauth:https://a/r#x#y", "oidc:https://a/r#x#y", True),
        ("oauth:x", "oidc:x", False),
        ("oauth:x", "oidc:https://a/r#x", False),
        (AGENT_ID, "agent", False),
        (AGENT_ID, "operator", False),
        ("oauth:", "oidc:", False),
    ],
)
def test_one_person_is_recognised_under_both_kinds_of_name(
    one: str, other: str, same: bool
) -> None:
    """Compares an agent's caller with an operator's name.

    Checks they are one person only when both name a subject at the same issuer; a name that does
    not spell out an issuer is nobody's.
    """
    assert same_person(one, other) is same
    assert same_person(other, one) is same


def test_a_name_is_read_back_as_it_was_written() -> None:
    """Writes a name for a subject holding a `#` and checks it reads back as the same issuer and
    subject, since an issuer has no fragment and the first `#` ends it."""
    name = person_name("oidc", ISSUER, "jan#EXT#acme")
    assert person_of(name) == (ISSUER, "jan#EXT#acme")
    assert person_of("oidc:jan") is None
