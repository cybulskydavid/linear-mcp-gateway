"""The operator's pages: sign-in through a Keycloak realm, review, decision, outcome.

The realm is a fake served through the gateway's OIDC transport: real RSA keys, real signed ID
tokens, and a token endpoint that checks the PKCE verifier against the challenge the gateway sent.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from proxy.integrations.linear.errors import LinearUnavailable
from proxy.settings import ProxySettings
from support.fake_keycloak import ISSUER, FakeKeycloak
from support.fake_linear import MockLinearAdapter
from support.gateway_helpers import (
    ANOTHER_TEAM,
    TEAM_ID,
    agent_client,
    approve_without_executing,
    call_tool,
    change_state,
    create_issue,
    decide,
    expire_all_proposals,
    form_fields,
    gateway_app,
    gateway_settings,
    linear_holding,
    linear_settings,
    proposal_payload,
    propose,
    sign_in,
    stored,
)


def _settings(tmp_path: Path, **overrides: Any) -> ProxySettings:
    return gateway_settings(tmp_path, **overrides)


@pytest.mark.named_runs
def test_an_approval_whose_stored_title_is_not_text_is_listed_as_one_that_cannot_be_read(
    client: TestClient, tmp_path: Path
) -> None:
    """Approves a creation without carrying it out, then stores a number as its request's title.

    Checks the operators' list of approvals not carried out names it as one that cannot be read,
    as its page does, and not by the number.
    """
    approval_id = propose(client)
    approve_without_executing(tmp_path, approval_id)
    assert (
        change_state(
            _settings(tmp_path),
            "UPDATE operations SET request = jsonb_set(request, '{title}', '5') "
            "WHERE approval_request_id = :approval_id",
            approval_id=approval_id,
        )
        == 1
    )
    sign_in(client)

    page = client.get("/operator").text
    link = re.search(rf'<a href="/operator/proposals/{re.escape(approval_id)}">([^<]*)</a>', page)

    assert link is not None and link.group(1) == "(cannot be read)"
    assert "cannot be read" in client.get(f"/operator/proposals/{approval_id}").text


@pytest.mark.named_runs
def test_text_stored_before_a_rule_refused_it_is_shown_with_what_it_hides(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes a creation, then stores tag characters in its title, and a variation selector after
    a letter and a private-use character in its description, as a gateway before the rule that
    refuses them stored them. Reads the queue and the proposal's page, then approves it without
    carrying it out and reads the list of approvals not carried out.

    Checks each of those characters is shown as its code point, marked, where it stands in the
    text, on every page that shows the text.
    """
    approval_id = propose(client)
    assert (
        change_state(
            _settings(tmp_path),
            "UPDATE operations SET request = request || jsonb_build_object("
            "'title', CAST(:title AS text), 'description', CAST(:description AS text)) "
            "WHERE approval_request_id = :approval_id",
            title="Checkout fails\U000e0068\U000e0069",
            description="Update the READ\ufe00ME\ue000 now",
            approval_id=approval_id,
        )
        == 1
    )
    sign_in(client)
    listed = rf'<a href="/operator/proposals/{re.escape(approval_id)}">(.*?)</a>'
    title = "Checkout fails<mark>[U+E0068]</mark><mark>[U+E0069]</mark>"

    waiting = re.search(listed, client.get("/operator").text)
    page = client.get(f"/operator/proposals/{approval_id}").text
    approve_without_executing(tmp_path, approval_id)
    not_carried_out = re.search(listed, client.get("/operator").text)

    assert waiting is not None and waiting.group(1) == title
    assert f"<p><strong>{title}</strong></p>" in page
    assert "<pre>Update the READ<mark>[U+FE00]</mark>ME<mark>[U+E000]</mark> now</pre>" in page
    assert not_carried_out is not None and not_carried_out.group(1) == title


# A zero-width space between two letters of English, which the rules for readable text refuse.
_HIDDEN = {"title": "Checkout fails\u200bin EU", "description": "Update the READ\u200bME now"}


@pytest.mark.named_runs
@pytest.mark.parametrize("field", ["title", "description"])
def test_text_stored_before_a_rule_refused_it_can_be_rejected_but_not_approved(
    client: TestClient, tmp_path: Path, field: str
) -> None:
    """Proposes a creation, then stores a zero-width space in its title or description, as a
    gateway before the rule that refuses it stored it. Opens its page, approves it there, then
    rejects it.

    Checks the page says why it cannot be approved, that a proposal without that text takes its
    source case over while a rejection closes the case, and offers only the rejection; the approval
    is refused as a conflict that leaves the proposal waiting, and the rejection is recorded.
    """
    approval_id = propose(client)
    assert (
        change_state(
            _settings(tmp_path),
            "UPDATE operations SET request = request || "
            "jsonb_build_object(CAST(:field AS text), CAST(:text AS text)) "
            "WHERE approval_request_id = :approval_id",
            field=field,
            text=_HIDDEN[field],
            approval_id=approval_id,
        )
        == 1
    )
    refusal = "now refuses from agents, so it can be neither approved nor carried out"
    advice = "without that text takes the case over; a rejection of this one closes the case"
    sign_in(client)
    page = client.get(f"/operator/proposals/{approval_id}").text
    approved = decide(client, approval_id)
    waiting = stored(client, approval_id).state.value
    rejected = decide(client, approval_id, reject=True)

    assert refusal in page and advice in page and "<mark>[U+200B]</mark>" in page
    assert 'value="approve"' not in page and 'value="reject"' in page
    assert approved.status_code == 409 and refusal in approved.text
    assert waiting == "pending_approval"
    assert rejected.status_code == 200
    assert stored(client, approval_id).state.value == "rejected"


@pytest.mark.named_runs
def test_an_approval_of_text_a_rule_now_refuses_is_shown_as_never_carried_out(
    client: TestClient, tmp_path: Path
) -> None:
    """Proposes a creation, stores a zero-width space in its title, as a gateway before the rule
    that refuses it stored it, and approves it without carrying it out, as an approval given
    before that rule. Opens its page, then withdraws the approval there.

    Checks the page says it will not be carried out, that a proposal without that text takes its
    source case over, and that withdrawing closes the case, and does not say the gateway keeps
    trying; the withdrawal is recorded as a rejection.
    """
    approval_id = propose(client)
    assert (
        change_state(
            _settings(tmp_path),
            "UPDATE operations SET request = request || "
            "jsonb_build_object('title', CAST(:title AS text)) "
            "WHERE approval_request_id = :approval_id",
            title=_HIDDEN["title"],
            approval_id=approval_id,
        )
        == 1
    )
    approve_without_executing(tmp_path, approval_id)
    sign_in(client)
    page = client.get(f"/operator/proposals/{approval_id}").text
    withdrawn = decide(client, approval_id, reject=True)

    assert "Approved, but it will not be carried out" in page
    assert "without that text takes the case over; withdrawing this approval closes" in page
    assert "A withdrawal counts as a rejection, and is final: it closes the proposal's" in page
    assert "keeps trying" not in page and "as soon as it can" not in page
    assert 'value="approve"' not in page and 'value="reject"' in page
    assert withdrawn.status_code == 200
    assert stored(client, approval_id).state.value == "rejected"


@contextmanager
def _gateway(tmp_path: Path, realm: FakeKeycloak) -> Iterator[TestClient]:
    """An agent-authenticated client of a gateway whose operators sign in through `realm`."""
    settings = _settings(tmp_path)
    with agent_client(settings, app=gateway_app(settings, realm=realm)) as client:
        yield client


@pytest.fixture
def realm() -> FakeKeycloak:
    return FakeKeycloak()


def _sign_in(client: TestClient, realm: FakeKeycloak, **claims: Any) -> httpx2.Response:
    """Walks one sign-in as the realm's operator, from `/operator/login` to the callback."""
    claims.setdefault("preferred_username", "alice")
    return sign_in(client, claims.pop("sub", realm.subject), realm=realm, **claims)


_form_fields = form_fields


@pytest.mark.named_runs
def test_an_operator_signs_in_reviews_and_approves_under_their_own_identity(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Proposes a creation as the agent, then signs in through the realm as alice and approves it.

    Checks the queue lists the proposal, the page shows its exact text, the approval answers with
    the issue, and the audit trail files the decision under alice's durable subject with her name
    beside it.
    """
    with _gateway(tmp_path, realm) as client:
        proposal = create_issue(client)
        approval_id = proposal["approval_request_id"]

        assert _sign_in(client, realm).headers["location"] == "/operator"
        queue = client.get("/operator")
        assert "Signed in as alice" in queue.text and approval_id in queue.text

        page = client.get(f"/operator/proposals/{approval_id}").text
        assert proposal_payload()["description"] in page
        decided = client.post(
            f"/operator/proposals/{approval_id}",
            data={**_form_fields(page), "decision": "approve", "justification": "SLA breach"},
        )

        assert decided.status_code == 200
        assert "completed" in decided.text and "MOCK-" in decided.text
        events = client.get("/trace/run-safety").json()["events"]
    approved = next(e for e in events if e["event_type"] == "tool.create_linear_issue.approved")
    executed = next(e for e in events if e["event_type"] == "tool.create_linear_issue.executed")
    assert approved["details"]["approver_id"] == f"oidc:{ISSUER}#{realm.subject}"
    assert approved["details"]["approver_name"] == "alice"
    assert executed["details"]["approver_id"] == f"oidc:{ISSUER}#{realm.subject}"


@pytest.mark.named_runs
def test_the_page_does_not_offer_an_approval_for_a_target_no_longer_served(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Makes a proposal, then starts the gateway for another team and opens its page.

    Checks the page names the team the proposal is for and the one now served, and offers only the
    rejection: an approval would be recorded and never carried out.
    """
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
    settings = _settings(tmp_path, linear=linear_settings(team_id=ANOTHER_TEAM))
    with agent_client(settings, app=gateway_app(settings, realm=realm)) as client:
        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}").text
    assert f"Linear, team {TEAM_ID}" in page
    assert f"Linear, team {ANOTHER_TEAM}, so an approval would not be carried out" in page
    assert 'value="approve"' not in page and 'value="reject"' in page


@pytest.mark.named_runs
def test_the_page_says_when_a_proposal_expired(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Opens the page of a proposal nobody decided in time. Checks it says so, not that it waits."""
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        expire_all_proposals(tmp_path)
        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}").text
    assert "<strong>expired</strong>" in page and "Waiting for an operator" not in page
    assert 'name="decision"' not in page


@pytest.mark.named_runs
def test_the_queue_page_leads_to_every_proposal(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Leaves more proposals waiting than one page holds, the newest last, and follows the links.

    Checks each proposal is reachable and a cursor that is none leads back to the first page.
    """
    with (
        _gateway(tmp_path, realm) as client,
        patch("proxy.interfaces.operator_web.PENDING_QUEUE_DEFAULT", 2),
    ):
        made = [propose(client, run_id=f"run-{number}") for number in range(5)]
        _sign_in(client, realm)
        seen, link = "", "/operator"
        for _ in range(3):
            page = client.get(link).text
            seen += page
            following = re.search(r'href="(/operator\?after=[^"]+)"', page)
            link = following[1] if following else ""
        assert link == ""
        assert all(approval_id in seen for approval_id in made)
        lost = client.get("/operator?after=nonsense", follow_redirects=False)
        assert lost.status_code == 303 and lost.headers["location"] == "/operator"


@pytest.mark.named_runs
def test_a_rejection_from_the_page_is_final_and_filed_under_the_operator(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Rejects a proposal from its page and checks the agent's retry gets `rejected` with the
    operator's subject as the one who refused it."""
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}").text
        client.post(
            f"/operator/proposals/{approval_id}",
            data={**_form_fields(page), "decision": "reject", "justification": "Known issue"},
        )
        retry = create_issue(client, approval_id)
    assert retry["status"] == "rejected"
    assert retry["rejected_by"] == f"oidc:{ISSUER}#{realm.subject}"


@pytest.mark.named_runs
def test_an_operator_withdraws_an_approval_from_the_page(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Approves a proposal while Linear cannot be called, in a gateway whose operators can only sign
    in, then withdraws it in the browser.

    Checks the queue still shows the approval, which the gateway would carry out by itself later,
    its page offers the withdrawal and no second approval, and that nothing is left to carry out.
    """
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        page = f"/operator/proposals/{approval_id}"
        _sign_in(client, realm)
        with patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()):
            client.post(
                page,
                data={
                    **_form_fields(client.get(page).text),
                    "decision": "approve",
                    "justification": "SLA breach",
                },
            )
            queue = client.get("/operator").text
            assert "Approved and not carried out" in queue and approval_id in queue
            shown = client.get(page).text
            assert 'value="reject"' in shown and 'value="approve"' not in shown
            withdrawn = client.post(
                page,
                data={
                    **_form_fields(shown),
                    "decision": "reject",
                    "justification": "Fixed meanwhile",
                },
            )
        assert "<strong>rejected</strong>" in withdrawn.text
        assert approval_id not in client.get("/operator").text
        retry = create_issue(client, approval_id)
        events = client.get("/trace/run-safety").json()["events"]
    assert retry["status"] == "rejected" and retry["justification"] == "Fixed meanwhile"
    assert events[-1]["details"]["withdrew_approval"] == "true"


def _approve_on_the_page(client: TestClient, approval_id: str) -> None:
    page = f"/operator/proposals/{approval_id}"
    client.post(
        page,
        data={
            **_form_fields(client.get(page).text),
            "decision": "approve",
            "justification": "SLA breach",
        },
    )


@pytest.mark.parametrize(
    "heading,outage",
    [
        ("Approved and not carried out", {"target": "ensure_ready", "error": LinearUnavailable()}),
        ("Operations to settle", {"target": "create_issue", "error": TimeoutError()}),
    ],
    ids=["approved", "to-settle"],
)
@pytest.mark.named_runs
def test_the_queue_leads_to_every_operation_an_outage_left(
    tmp_path: Path, realm: FakeKeycloak, heading: str, outage: dict[str, Any]
) -> None:
    """Approves more proposals during an outage than one page holds, and follows the section's own
    links from the queue, with more proposals waiting for a decision as well.

    Checks every operation is on exactly one page, and a cursor that is none leads back.
    """
    with (
        _gateway(tmp_path, realm) as client,
        patch("proxy.interfaces.operator_web.PENDING_QUEUE_DEFAULT", 2),
        patch.object(MockLinearAdapter, outage["target"], side_effect=outage["error"]),
    ):
        _sign_in(client, realm)
        left = [propose(client, run_id=f"run-{number}") for number in range(5)]
        for approval_id in left:
            _approve_on_the_page(client, approval_id)
        for number in range(3):
            propose(client, run_id=f"run-waiting-{number}")

        first = client.get("/operator").text
        assert heading in first
        assert re.search(r'href="/operator\?after=', first), "the queue has its own next page"
        seen = re.findall(r"/operator/proposals/([0-9a-f-]{36})", first[first.index(heading) :])
        link = re.search(r'href="(/operator/unfinished/[^"]+)"', first)
        while link and len(seen) < 20:
            page = client.get(link[1]).text
            assert heading in page
            seen += re.findall(r"/operator/proposals/([0-9a-f-]{36})", page)
            link = re.search(r'href="(/operator/unfinished/[^"]+after=[^"]+)"', page)
        assert sorted(seen) == sorted(left)
        section = re.search(r'href="(/operator/unfinished/[^"?]+)', first)
        assert section is not None
        lost = client.get(f"{section[1]}?after=nonsense", follow_redirects=False)
        assert lost.status_code == 303 and lost.headers["location"] == "/operator"
        client.cookies.clear()
        stranger = client.get(section[1], follow_redirects=False)
        assert stranger.headers["location"] == f"/operator/login?next={section[1]}"


@pytest.mark.parametrize("damage", ["null", "{}", '{"run_id": "run-1", "title": 5}', "[]"])
@pytest.mark.named_runs
def test_a_damaged_proposal_hides_no_other(
    tmp_path: Path, realm: FakeKeycloak, damage: str
) -> None:
    """Damages the stored request of one waiting proposal and of one approval Linear could not take.

    Checks the queue still opens and shows the others and the damaged approval, whose page says it
    cannot be read and offers nothing.
    """
    with _gateway(tmp_path, realm) as client:
        _sign_in(client, realm)
        waiting, bad_waiting, approved, bad_approved = (
            propose(client, run_id=f"run-{number}") for number in range(4)
        )
        with patch.object(MockLinearAdapter, "ensure_ready", side_effect=LinearUnavailable()):
            for approval_id in (approved, bad_approved):
                _approve_on_the_page(client, approval_id)
            for approval_id in (bad_waiting, bad_approved):
                change_state(
                    _settings(tmp_path),
                    "UPDATE operations SET request = CAST(:damage AS jsonb) "
                    "WHERE approval_request_id = :approval_id",
                    damage=damage,
                    approval_id=approval_id,
                )
            queue = client.get("/operator", follow_redirects=False)
            page = client.get(f"/operator/proposals/{bad_approved}")
    assert queue.status_code == 200
    assert all(one in queue.text for one in (waiting, approved, bad_approved))
    assert bad_waiting not in queue.text
    assert "cannot be read" in page.text and 'name="decision"' not in page.text


@pytest.mark.named_runs
def test_the_page_offers_no_withdrawal_once_there_is_nothing_to_withdraw(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Opens the page of an approval that was carried out, and of one that expired before it was."""
    with _gateway(tmp_path, realm) as client:
        done, expired = (propose(client, run_id=run_id) for run_id in ("run-done", "run-expired"))
        _sign_in(client, realm)
        for approval_id, unreachable in ((done, False), (expired, True)):
            page = f"/operator/proposals/{approval_id}"
            with patch.object(
                MockLinearAdapter,
                "ensure_ready",
                side_effect=LinearUnavailable() if unreachable else None,
            ):
                client.post(
                    page,
                    data={
                        **_form_fields(client.get(page).text),
                        "decision": "approve",
                        "justification": "SLA breach",
                    },
                )
        expire_all_proposals(tmp_path)
        assert "Approved and not carried out" not in client.get("/operator").text
        for approval_id in (done, expired):
            assert 'name="decision"' not in client.get(f"/operator/proposals/{approval_id}").text


@pytest.mark.named_runs
def test_an_operator_closes_an_operation_from_the_page(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Loses Linear's answer, finds no issue, and closes the operation in the browser.

    Checks the page offers it, a form that is not theirs and a justification that says nothing are
    refused, and the decision is filed under the person.
    """
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        page = f"/operator/proposals/{approval_id}"
        _sign_in(client, realm)
        with patch.object(MockLinearAdapter, "create_issue", side_effect=TimeoutError()):
            _approve_on_the_page(client, approval_id)
        change_state(
            _settings(tmp_path), "UPDATE operations SET used_at = '2026-01-01T00:00:00+00:00'"
        )
        shown = client.get(page).text
        csrf = _form_fields(shown)["csrf"]
        with patch.object(MockLinearAdapter, "get_issue", linear_holding()):
            forged = client.post(f"{page}/close", data={"csrf": "x", "justification": "Looked"})
            short = client.post(f"{page}/close", data={"csrf": csrf, "justification": "ok"})
            closed = client.post(f"{page}/close", data={"csrf": csrf, "justification": "Looked"})
        assert approval_id not in client.get("/operator").text
        recorded = client.get("/trace/run-safety").json()["events"][-1]["details"]
    assert "Close without an issue" in shown
    assert (forged.status_code, short.status_code) == (403, 422)
    assert "<strong>closed</strong>" in closed.text
    assert recorded["approver_id"] == f"oidc:{ISSUER}#{realm.subject}"
    assert recorded["approver_name"] == "alice"


@pytest.mark.parametrize(
    "claims",
    [
        {"realm_access": {"roles": ["offline_access"]}},
        {"aud": "another-client"},
        {"iss": "https://sso.example.test/realms/other"},
        {"nonce": "replayed"},
        {"exp": 1_000_000_000},
        {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
    ],
    ids=["no-operator-role", "audience", "issuer", "nonce", "expired", "foreign-key"],
)
def test_a_sign_in_the_gateway_cannot_trust_leaves_no_session(
    tmp_path: Path, realm: FakeKeycloak, claims: dict[str, Any]
) -> None:
    """Signs in with an ID token that lacks the operator role, was issued to another client or by
    another realm, carries another sign-in's nonce, has expired, or is signed by a key the realm
    never published.

    Each is refused, and the operator pages still send the browser to sign in.
    """
    with _gateway(tmp_path, realm) as client:
        refused = _sign_in(client, realm, **claims)
        assert refused.status_code == 403
        assert client.get("/operator", follow_redirects=False).headers["location"] == (
            "/operator/login?next=/operator"
        )


@pytest.mark.named_runs
def test_the_pages_need_a_session_of_their_own(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Checks the agent credential opens no operator page, that a callback this browser did not
    start is refused, and that a tampered session cookie counts as no session."""
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        page = client.get(f"/operator/proposals/{approval_id}", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == f"/operator/login?next=/operator/proposals/{approval_id}"

        forged = client.get(
            "/operator/callback", params={"code": "c", "state": "s"}, follow_redirects=False
        )
        assert forged.status_code == 400

        _sign_in(client, realm)
        session = client.cookies.get("operator_session")
        # The signature's first character, not its last: the last carries bits base64 ignores, so
        # a change there can leave the signature as it was.
        signed, signature = session.rsplit(".", 1)
        changed = "B" if signature[0] == "A" else "A"
        # Replaced, not added beside it: with both, which one the page reads depends on the order
        # the client sends them in, and that differs between versions of the client.
        client.cookies.delete("operator_session")
        client.cookies.set(
            "operator_session", f"{signed}.{changed}{signature[1:]}", path="/operator"
        )
        tampered = client.get("/operator", follow_redirects=False)
        assert tampered.headers["location"] == "/operator/login?next=/operator"


def _signed_in_from(client: TestClient, realm: FakeKeycloak, login: str) -> str:
    """Walks a sign-in that starts at `login`, and returns where its callback sends the browser."""
    started = client.get(login, follow_redirects=False)
    assert started.status_code == 303
    code, state = realm.authorize(started.headers["location"], preferred_username="alice")
    done = client.get(
        "/operator/callback", params={"code": code, "state": state}, follow_redirects=False
    )
    assert done.status_code == 303
    return done.headers["location"]


@pytest.mark.named_runs
def test_a_sign_in_from_a_link_returns_to_its_proposal(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Opens the proposal a notification links to without a session, and signs in from there.

    Checks the sign-in ends on that proposal rather than on the queue.
    """
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        page = f"/operator/proposals/{approval_id}"
        turned_away = client.get(page, follow_redirects=False)
        assert _signed_in_from(client, realm, turned_away.headers["location"]) == page
        assert approval_id in client.get(page).text


@pytest.mark.parametrize(
    "target",
    [
        "https://elsewhere.example/operator",
        "//elsewhere.example/operator",
        "/operator/../health",
        "/approvals",
        "/operator?after=x",
        "/operator/%2e%2e/health",
    ],
)
def test_a_sign_in_returns_only_to_the_operators_pages(
    tmp_path: Path, realm: FakeKeycloak, target: str
) -> None:
    """Starts a sign-in that asks to return to another site, out of the operator's pages, or to a
    path that is not a page's name. Each ends on the queue instead."""
    with _gateway(tmp_path, realm) as client:
        login = client.build_request("GET", "/operator/login", params={"next": target}).url
        assert _signed_in_from(client, realm, str(login)) == "/operator"


@pytest.mark.named_runs
def test_tokens_that_are_not_ascii_are_refused_rather_than_failing(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Sends a callback state, a decision's form token and a sign-out's form token that are not
    ASCII, which a constant-time comparison of text cannot take. Each is refused like any other
    wrong token, and the proposal still waits."""
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        client.get("/operator/login", follow_redirects=False)
        callback = client.get(
            "/operator/callback", params={"code": "c", "state": "żółw"}, follow_redirects=False
        )
        assert callback.status_code == 400

        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}").text
        decision = client.post(
            f"/operator/proposals/{approval_id}",
            data={
                **_form_fields(page),
                "csrf": "żółw",
                "decision": "approve",
                "justification": "Forged",
            },
        )
        signed_out = client.post("/operator/logout", data={"csrf": "żółw"})
        assert [decision.status_code, signed_out.status_code] == [403, 403]
        assert approval_id in client.get("/operator").text


@pytest.mark.parametrize(
    "address,secure",
    [
        ("HTTPS://gateway.example.com", True),
        ("https://gateway.example.com", True),
        ("http://127.0.0.1:8000", False),
    ],
)
def test_the_cookies_are_secure_on_an_https_address_however_it_is_written(
    tmp_path: Path, realm: FakeKeycloak, address: str, secure: bool
) -> None:
    """Starts a sign-in on gateways whose address is written with an upper-case scheme, a
    lower-case one, and plain loopback HTTP. Checks the cookie is `Secure` exactly on HTTPS."""
    settings = _settings(tmp_path, public_base_url=address)
    with TestClient(gateway_app(settings, realm=realm), base_url="http://localhost:8000") as client:
        started = client.get("/operator/login", follow_redirects=False)
    assert started.status_code == 303
    flags = [flag.strip().lower() for flag in started.headers["set-cookie"].split(";")]
    assert ("secure" in flags) is secure


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://[::1/realms/acme/protocol/openid-connect/auth",
        "https://sso.example.test:auth/realms/acme/protocol/openid-connect/auth",
    ],
)
def test_a_sign_in_is_refused_with_a_page_when_an_endpoint_cannot_be_read(
    tmp_path: Path, realm: FakeKeycloak, endpoint: str
) -> None:
    """Has the realm name its authorization endpoint with an IPv6 address left open, or with a port
    that is not a number, then starts an operator's sign-in.

    Checks the gateway answers with its page for a sign-in it cannot start, saying why, rather than
    failing or sending the browser to the endpoint.
    """
    realm.configuration["authorization_endpoint"] = endpoint
    app = gateway_app(_settings(tmp_path), realm=realm)
    with TestClient(app, base_url="http://localhost:8000", raise_server_exceptions=False) as client:
        started = client.get("/operator/login", follow_redirects=False)
    assert started.status_code == 502
    assert "Sign-in unavailable" in started.text
    assert "not a valid https URL" in started.text


class _Lines(logging.Handler):
    """Keeps the lines a logger writes."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_the_access_log_leaves_out_the_sign_in_code(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Logs the requests a sign-in makes as the server's access log does, once a gateway has
    started. Checks the callback's line keeps its path and loses the code and the state, and that
    the other lines keep their queries."""
    # Read at the logger itself: a server started by another test configures it not to propagate.
    access, written = logging.getLogger("uvicorn.access"), _Lines()
    level = access.level
    access.addHandler(written)
    access.setLevel(logging.INFO)
    try:
        with _gateway(tmp_path, realm):
            line = '%s - "%s %s HTTP/%s" %d'
            callback = "/operator/callback?code=c0de&state=st4te"
            access.info(line, "10.0.0.1:5000", "GET", callback, "1.1", 303)
            access.info(line, "10.0.0.1:5000", "GET", "/operator?after=cursor", "1.1", 200)
    finally:
        access.removeHandler(written)
        access.setLevel(level)
    assert written.lines == [
        '10.0.0.1:5000 - "GET /operator/callback HTTP/1.1" 303',
        '10.0.0.1:5000 - "GET /operator?after=cursor HTTP/1.1" 200',
    ]


@pytest.mark.named_runs
def test_a_decision_needs_the_token_from_the_operators_own_form(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Posts a decision with a signed-in session but without the form's token, as another site
    would through the operator's browser. Checks it is refused and the proposal still waits."""
    with _gateway(tmp_path, realm) as client:
        approval_id = propose(client)
        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}").text
        fields = {**_form_fields(page), "csrf": "guessed"}
        refused = client.post(
            f"/operator/proposals/{approval_id}",
            data={**fields, "decision": "approve", "justification": "Forged"},
        )
        assert refused.status_code == 403
        assert approval_id in client.get("/operator").text


@pytest.mark.named_runs
def test_the_agents_text_is_shown_never_interpreted(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Proposes a creation whose title and description carry markup, and checks the operator's
    page shows them as text."""
    payload = {
        **proposal_payload(),
        "title": "<script>alert(1)</script>",
        "description": '<img src=x onerror="alert(2)">',
    }
    with _gateway(tmp_path, realm) as client:
        approval_id = call_tool(client, "create_linear_issue", payload)["approval_request_id"]
        _sign_in(client, realm)
        page = client.get(f"/operator/proposals/{approval_id}")
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text
    assert "<img" not in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
