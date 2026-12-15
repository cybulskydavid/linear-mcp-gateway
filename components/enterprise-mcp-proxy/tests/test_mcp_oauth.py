"""MCP clients authenticated with OAuth access tokens from a Keycloak realm.

The realm is the fake of `fake_keycloak`: real RSA keys, served through the gateway's identity
transport. Tokens are minted the way Keycloak issues them for a client whose scope adds
the gateway to the audience.
"""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient

from proxy.identity.auth import AccessTokenVerifier, AgentAuthenticator
from proxy.identity.oidc import (
    KEYS_MAX_AGE_SECONDS,
    KEYS_STALE_LIMIT_SECONDS,
    IssuerKeys,
    OidcClient,
    OidcError,
    ProviderUnavailable,
)
from proxy.identity.persons import CallerIdentity
from proxy.interfaces.bearer import verified_caller
from proxy.settings import ProxySettings
from support.fake_keycloak import ISSUER, OPERATOR_ROLE, PUBLIC_BASE_URL, RESOURCE, FakeKeycloak
from support.gateway_helpers import (
    AGENT_ID,
    agent_client,
    bearer,
    call_tool,
    create_issue,
    form_fields,
    gateway_app,
    gateway_settings,
    propose,
    rpc,
    service_of,
    session_of,
    sign_in,
)

METADATA = f"{PUBLIC_BASE_URL}/.well-known/oauth-protected-resource/mcp"


def _settings(tmp_path: Path, **overrides: Any) -> ProxySettings:
    return gateway_settings(tmp_path, **overrides)


def _access_token(realm: FakeKeycloak, subject: str, *, key: Any = None, **claims: Any) -> str:
    """An access token as the realm issues it for an MCP client that holds the gateway's scope."""
    return realm.access_token(subject, key=key, **claims)


@pytest.fixture
def realm() -> FakeKeycloak:
    return FakeKeycloak()


def _app(tmp_path: Path, realm: FakeKeycloak, **overrides: Any):
    return gateway_app(_settings(tmp_path, **overrides), realm=realm)


def test_the_gateway_says_who_issues_its_tokens(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Reads the protected resource metadata at the path-specific location and at the root.

    Checks both name the gateway's canonical resource, the realm as its authorization server, and
    the gateway's scope, and never `offline_access`, which the specification says a server should
    not ask for.
    """
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        documents = [
            client.get(path).json()
            for path in (
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-protected-resource",
            )
        ]
    for document in documents:
        assert document["resource"] == RESOURCE
        assert document["authorization_servers"] == [ISSUER]
        assert document["scopes_supported"] == ["linear-gateway"]
        assert "offline_access" not in document["scopes_supported"]


def test_a_request_without_a_valid_token_is_pointed_at_the_metadata(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Calls the MCP endpoint with no credential and with a token the realm never issued.

    Checks both are 401 with a challenge naming the scope and the resource metadata, and that only
    the second says the token was invalid.
    """
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        anonymous = client.post("/mcp/", json={})
        forged = client.post("/mcp/", json={}, headers=bearer("not-a-token"))

    assert anonymous.status_code == forged.status_code == 401
    assert anonymous.headers["www-authenticate"] == (
        f'Bearer scope="linear-gateway", resource_metadata="{METADATA}"'
    )
    assert forged.headers["www-authenticate"].startswith('Bearer error="invalid_token", ')
    assert f'resource_metadata="{METADATA}"' in forged.headers["www-authenticate"]


@pytest.mark.named_runs
def test_each_client_is_its_own_caller(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Gives two clients one tool call a minute each, and has the first propose a creation.

    Checks the proposal is filed under the first client's subject, that the second client sees
    none of the first one's trail, and that the first spending its budget leaves the second's
    untouched.
    """
    first, second = (str(uuid.uuid4()) for _ in range(2))
    first_token, second_token = (_access_token(realm, subject) for subject in (first, second))
    app = _app(tmp_path, realm, tool_calls_per_minute=1)

    with agent_client(_settings(tmp_path), token=first_token, app=app) as client:
        create_issue(client)
        call_tool(client, "read_policy", {"run_id": "run-safety"}, error="rate limit exceeded")
        queue = service_of(client).decisions.pending_proposals(limit=10, after=None)

        with session_of(client, second_token):
            assert client.get("/trace/run-safety").json()["events"] == []
            call_tool(client, "read_policy", {"run_id": "run-other"})

    assert queue.proposals[0].caller_id == f"oauth:{ISSUER}#{first}"


def test_a_session_answers_only_the_caller_who_opened_it(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Has one caller open a handshake-era session and another present its id; then has the
    opener come back with a token issued later.

    Checks the second caller is told the session does not exist whether they post to it, end it
    or listen on it, and that the session still answers the caller who opened it, by whichever of
    their tokens.
    """
    owner = str(uuid.uuid4())
    token, intruder = _access_token(realm, owner), _access_token(realm, str(uuid.uuid4()))
    renewed = _access_token(realm, owner, exp=int(time.time()) + 600)
    assert renewed != token

    with agent_client(_settings(tmp_path), token=token, app=_app(tmp_path, realm)) as client:
        client.headers.update(bearer(intruder))
        posted = client.post(
            "/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        )
        assert posted.status_code == 404
        assert client.delete("/mcp/").status_code == 404
        # Last: a stream the session did let them open would never end.
        assert client.get("/mcp/", headers={"Accept": "text/event-stream"}).status_code == 404

        client.headers.update(bearer(renewed))
        assert rpc(client, "tools/list", {})["tools"]


@pytest.mark.parametrize(
    "claims,status",
    [
        ({"aud": "another-api"}, 401),
        ({"iss": "https://sso.example.test/realms/other"}, 401),
        ({"exp": 1_000_000_000}, 401),
        ({"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)}, 401),
        ({"kid": "made-up"}, 401),
        ({"scope": "openid profile"}, 403),
    ],
    ids=["audience", "issuer", "expired", "foreign-key", "unknown-key-id", "missing-scope"],
)
def test_a_token_the_gateway_cannot_accept_is_refused(
    tmp_path: Path, realm: FakeKeycloak, claims: dict[str, Any], status: int
) -> None:
    """Presents tokens issued for another resource or by another realm, expired, signed by a key
    the realm never published or under a key id it does not have, and one without the gateway's
    scope.

    The first five are 401: the specification requires a server to accept only tokens issued for
    it. The last is valid but insufficient, so it is 403 with the scope it lacks.
    """
    key = claims.pop("key", None)
    token = _access_token(realm, str(uuid.uuid4()), key=key, **claims)
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        refused = client.post("/mcp/", json={}, headers=bearer(token))

    assert refused.status_code == status
    if status == 403:
        assert refused.headers["www-authenticate"] == (
            'Bearer error="insufficient_scope", scope="linear-gateway", '
            f'resource_metadata="{METADATA}"'
        )


@pytest.mark.parametrize(
    "published,algorithm,status",
    [
        ({}, "RS256", 200),
        ({"use": "sig", "key_ops": ["verify"]}, "RS256", 200),
        ({"alg": None}, "PS256", 200),
        ({"use": "enc"}, "RS256", 401),
        ({"key_ops": ["encrypt"]}, "RS256", 401),
        ({}, "PS256", 401),
        ({"alg": None}, "ES256", 401),
    ],
    ids=[
        "declared-algorithm",
        "for-signatures",
        "any-rsa-algorithm",
        "for-encryption",
        "not-for-verifying",
        "another-algorithm",
        "another-kind-of-key",
    ],
)
def test_a_key_checks_only_the_signatures_it_was_published_for(
    tmp_path: Path, realm: FakeKeycloak, published: dict[str, Any], algorithm: str, status: int
) -> None:
    """Publishes the realm's key as one for signatures, with and without the algorithm it signs
    with; then as one for encryption, as one for operations other than verifying, and declaring
    RS256 under a PS256 token; and presents an ES256 token under the id of the RSA key.

    Checks a token gets in only when the key it names was published to check its signature: a key
    is chosen by its id, its use, its algorithm and its kind, not by its id alone.
    """
    realm.published = published
    key = ec.generate_private_key(ec.SECP256R1()) if algorithm == "ES256" else None
    token = _access_token(realm, str(uuid.uuid4()), key=key, algorithm=algorithm)
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        assert client.get("/meta", headers=bearer(token)).status_code == status


def test_only_an_access_token_gets_in(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Checks a shared secret of the kind earlier versions accepted is refused, an access token of
    the realm is accepted, and one without the gateway's scope is refused as insufficient."""
    token = _access_token(realm, str(uuid.uuid4()))
    scopeless = _access_token(realm, str(uuid.uuid4()), scope="openid profile")
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        assert client.get("/meta", headers=bearer("agent-token")).status_code == 401
        assert client.get("/meta", headers=bearer(token)).status_code == 200
        assert client.get("/meta", headers=bearer(scopeless)).status_code == 403


@pytest.mark.named_runs
def test_nobody_approves_what_their_own_agent_proposed(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Has an agent propose two creations with alice's access token, and signs alice in as an
    operator of the same realm.

    Her access token here does not list the operator role, which a realm would only do if her
    operator account were another one; so the operator role cannot stop her, and the names are what
    is left. Checks her page offers no approval and a forged one is refused, that she can still
    reject, and that another operator approves the rest. The policy the gateway serves promises as
    much.
    """
    alice = str(uuid.uuid4())
    token = _access_token(realm, alice)
    settings = _settings(tmp_path)
    with agent_client(settings, token=token, app=gateway_app(settings, realm=realm)) as client:
        first, second = (propose(client, run_id=run_id) for run_id in ("run-first", "run-second"))
        sign_in(client, alice, realm=realm, preferred_username="alice")
        page = client.get(f"/operator/proposals/{first}").text
        assert "another operator has to approve it" in page
        assert 'value="approve"' not in page and 'value="reject"' in page

        def decide(approval_id: str, decision: str) -> httpx2.Response:
            fields = form_fields(client.get(f"/operator/proposals/{approval_id}").text)
            return client.post(
                f"/operator/proposals/{approval_id}",
                data={**fields, "decision": decision, "justification": "Looks right to me"},
            )

        refused = decide(first, "approve")
        assert refused.status_code == 403 and "under your own account" in refused.text
        assert decide(first, "reject").status_code == 200

        sign_in(client, str(uuid.uuid4()), realm=realm, preferred_username="bob")
        assert "MOCK-" in decide(second, "approve").text


@pytest.mark.parametrize(
    "realm_access,refusal",
    [
        ({"roles": [OPERATOR_ROLE, "offline_access"]}, "decides on proposals"),
        ({}, "does not list its holder's roles"),
    ],
    ids=["operator", "roles-not-shown"],
)
def test_an_operators_account_cannot_act_as_an_agent(
    tmp_path: Path, realm: FakeKeycloak, realm_access: dict[str, Any], refusal: str
) -> None:
    """Presents an access token of an operator whose subject in the agent's client is not the one
    their sign-in carries, as a realm with pairwise subjects gives them; and a token that lists no
    roles at all.

    Checks both are refused with 403 and no challenge, at the MCP endpoint and at the REST ones,
    so no proposal can be made under an account that could approve it, whatever its subject.
    """
    token = _access_token(realm, f"pairwise-{uuid.uuid4()}", realm_access=realm_access)
    with TestClient(_app(tmp_path, realm), base_url=PUBLIC_BASE_URL) as client:
        answers = [
            client.post("/mcp/", json={}, headers=bearer(token)),
            client.get("/meta", headers=bearer(token)),
        ]
    assert [answer.status_code for answer in answers] == [403, 403]
    assert all(refusal in answer.json()["detail"] for answer in answers)
    assert all("www-authenticate" not in answer.headers for answer in answers)


def test_unknown_key_ids_fetch_the_key_set_at_most_once_a_minute(realm: FakeKeycloak) -> None:
    """Asks for a key id the realm does not publish, again 30 seconds later, and again after 61.

    Checks the key set was fetched once at first use and once more only after a minute: tokens
    naming made-up key ids cannot make every request a call to the realm.
    """
    fetches: list[str] = []

    def counting(request: httpx2.Request) -> httpx2.Response:
        if str(request.url).endswith("/certs"):
            fetches.append(str(request.url))
        return realm.handle(request)

    now = [0.0]
    keys = IssuerKeys(
        ISSUER, httpx2.Client(transport=httpx2.MockTransport(counting)), clock=lambda: now[0]
    )
    for at in (0.0, 30.0, 61.0):
        now[0] = at
        with pytest.raises(ValueError):
            keys.signing_key("made-up", "RS256")

    assert len(fetches) == 2
    assert keys.signing_key("realm-key", "RS256") is not None
    assert len(fetches) == 2


class Provider:
    """The realm's endpoints with a switch, a count of key fetches, and a clock to age them by."""

    def __init__(self, realm: FakeKeycloak) -> None:
        self.up = True
        self.published = realm.handle
        self.fetches = 0
        self.now = 0.0
        self.keys = IssuerKeys(
            ISSUER,
            httpx2.Client(transport=httpx2.MockTransport(self._handle)),
            clock=lambda: self.now,
        )

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if not self.up:
            raise httpx2.ConnectError("down", request=request)
        self.fetches += str(request.url).endswith("/certs")
        return self.published(request)

    def withdraw_every_key(self) -> None:
        answer = self.published
        self.published = lambda request: (
            httpx2.Response(200, json={"keys": []})
            if str(request.url).endswith("/certs")
            else answer(request)
        )


def test_a_withdrawn_key_stops_working_though_its_id_is_known(realm: FakeKeycloak) -> None:
    """Uses one key id all along while the provider withdraws the key.

    Checks the set is not fetched for every token, that it is fetched again once it is ten minutes
    old even though the key id is known, and that the withdrawn key is then refused.
    """
    provider = Provider(realm)
    for at in (0.0, 300.0, KEYS_MAX_AGE_SECONDS - 1):
        provider.now = at
        assert provider.keys.signing_key("realm-key", "RS256") is not None
    assert provider.fetches == 1

    provider.withdraw_every_key()
    provider.now = KEYS_MAX_AGE_SECONDS
    with pytest.raises(ValueError, match="unknown signing key"):
        provider.keys.signing_key("realm-key", "RS256")
    assert provider.fetches == 2


@pytest.mark.parametrize("alg", [["RS256"], {"RS256": True}])
def test_an_algorithm_that_is_no_name_is_refused_like_a_wrong_one(
    realm: FakeKeycloak, alg: Any
) -> None:
    """Asks for the realm's key for a token whose header names its algorithm as a list or an
    object, which nothing before the signature check stops.

    Checks it is refused as an algorithm the key does not sign with, the `ValueError` callers
    expect from a bad token, and not with an error from looking the value up.
    """
    with pytest.raises(ValueError, match="does not sign with the token's algorithm"):
        Provider(realm).keys.signing_key("realm-key", alg)


def test_keys_outlive_a_short_outage_of_the_provider_and_not_a_long_one(
    realm: FakeKeycloak,
) -> None:
    """Takes the provider down after one fetch and asks for a known key every minute for two hours.

    Checks the last set serves for an hour and no longer, and that the provider answering again
    brings the keys back. With no set at all, nothing is accepted.
    """
    provider = Provider(realm)
    assert provider.keys.signing_key("realm-key", "RS256") is not None
    provider.up = False
    for minute in range(1, 120):
        provider.now = minute * 60.0
        if provider.now < KEYS_STALE_LIMIT_SECONDS:
            assert provider.keys.signing_key("realm-key", "RS256") is not None
        else:
            with pytest.raises(ProviderUnavailable):
                provider.keys.signing_key("realm-key", "RS256")
    provider.up = True
    provider.now += 60
    assert provider.keys.signing_key("realm-key", "RS256") is not None

    never_reached = Provider(realm)
    never_reached.up = False
    with pytest.raises(ProviderUnavailable):
        never_reached.keys.signing_key("realm-key", "RS256")


def test_one_slow_refresh_does_not_hold_up_requests_the_keys_can_serve(
    realm: FakeKeycloak,
) -> None:
    """Has the provider hang on the refresh of an aged set while other requests use a known key.

    Checks they go on with the set there is.
    """
    provider = Provider(realm)
    assert provider.keys.signing_key("realm-key", "RS256") is not None
    provider.now = KEYS_MAX_AGE_SECONDS
    hanging, release = Event(), Event()
    answer = provider.published

    def slow(request: httpx2.Request) -> httpx2.Response:
        hanging.set()
        assert release.wait(10)
        return answer(request)

    provider.published = slow
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            refreshing = pool.submit(provider.keys.signing_key, "realm-key", "RS256")
            assert hanging.wait(10)
            assert provider.keys.signing_key("realm-key", "RS256") is not None
            assert not refreshing.done()
        finally:
            release.set()
        assert refreshing.result(10) is not None


def test_requests_naming_a_new_key_wait_for_the_fetch_that_brings_it(realm: FakeKeycloak) -> None:
    """Rotates the provider's key, and has two requests name the new one while it is fetched.

    Checks both get it from a single fetch: the second must not be refused for arriving early.
    """
    provider = Provider(realm)
    assert provider.keys.signing_key("realm-key", "RS256") is not None
    provider.now = 61.0
    answer = provider.published
    hanging, release = Event(), Event()

    def rotated(request: httpx2.Request) -> httpx2.Response:
        if not str(request.url).endswith("/certs"):
            return answer(request)
        hanging.set()
        assert release.wait(10)
        (key,) = answer(request).json()["keys"]
        return httpx2.Response(200, json={"keys": [{**key, "kid": "new-key"}]})

    provider.published = rotated
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(provider.keys.signing_key, "new-key", "RS256")
            assert hanging.wait(10)
            second = pool.submit(provider.keys.signing_key, "new-key", "RS256")
            time.sleep(0.1)
            assert not second.done()
        finally:
            release.set()
        assert first.result(10) is not None and second.result(10) is not None
    assert provider.fetches == 2


def test_an_identity_is_taken_from_the_guard_only_for_the_header_it_checked(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Asks who sent a request whose guard proved one header, and which carries another.

    Checks the credential it carries is what counts.
    """
    authenticator = AgentAuthenticator(
        _settings(tmp_path), transport=httpx2.MockTransport(realm.handle)
    )
    proved = ("Bearer someone-else", CallerIdentity(user_id="someone-else"))
    request = SimpleNamespace(
        headers={"authorization": "Bearer " + _access_token(realm, "agent")},
        scope={"proxy.verified_caller": proved},
    )
    assert verified_caller(request, authenticator).user_id == AGENT_ID
    request.headers = {"authorization": proved[0]}
    assert verified_caller(request, authenticator).user_id == "someone-else"


def test_a_provider_that_cannot_be_asked_is_503_and_not_a_bad_token(
    tmp_path: Path, realm: FakeKeycloak
) -> None:
    """Presents a good token to a gateway that has never reached the provider.

    Checks the MCP mount and the REST endpoints answer 503, without a challenge that would send the
    client to sign in again at a provider that is down.
    """
    token = _access_token(realm, str(uuid.uuid4()))
    down = FakeKeycloak()
    down.handle = lambda request: httpx2.Response(502)
    app = gateway_app(_settings(tmp_path), realm=down)
    with TestClient(app, base_url=PUBLIC_BASE_URL) as client:
        answers = [
            client.post("/mcp/", json={}, headers=bearer(token)),
            client.get("/meta", headers=bearer(token)),
        ]
    assert [answer.status_code for answer in answers] == [503, 503]
    assert all("www-authenticate" not in answer.headers for answer in answers)


@pytest.mark.named_runs
def test_one_tool_call_checks_its_token_once(tmp_path: Path, realm: FakeKeycloak) -> None:
    """Counts signature checks while an agent calls tools, reads the policy resource and lists the
    catalog, and then has another person call a tool in a session of their own on the same client.

    Checks each request costs one check, and that the second person's calls are theirs: what was
    proved belongs to the request, not to the client that sent it.
    """
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    checks: list[str] = []
    caller = AccessTokenVerifier.caller

    def counted(self: AccessTokenVerifier, token: str) -> CallerIdentity:
        identity = caller(self, token)
        checks.append(identity.user_id)
        return identity

    app = _app(tmp_path, realm)
    token = _access_token(realm, first)
    with (
        patch.object(AccessTokenVerifier, "caller", counted),
        agent_client(_settings(tmp_path), token=token, app=app) as client,
    ):
        for method, params in (
            ("tools/call", {"name": "read_policy", "arguments": {"run_id": "run-a"}}),
            ("resources/read", {"uri": "support://policies/ticket_routing.md"}),
            ("prompts/get", {"name": "incident_escalation", "arguments": {"incident": "x"}}),
            ("tools/list", {}),
        ):
            checks.clear()
            rpc(client, method, params)
            assert len(checks) == 1, method

        with session_of(client, _access_token(realm, second)):
            checks.clear()
            call_tool(client, "read_policy", {"run_id": "run-a"})
            assert checks == [f"oauth:{ISSUER}#{second}"]
            mine = client.get("/trace/run-a").json()["events"]
    assert len(mine) == 1 and second in mine[0]["caller_id"]


def test_oauth_settings_need_an_exact_https_issuer(tmp_path: Path) -> None:
    """Configures OAuth with a plain-HTTP issuer and with a trailing slash; each is refused before
    startup."""
    from pydantic import ValidationError

    for issuer in ("http://sso.example.test/realms/acme", f"{ISSUER}/"):
        with pytest.raises(ValidationError):
            _settings(tmp_path, oauth_issuer=issuer)


def _published(issuer: str, **endpoints: str) -> dict[str, str]:
    """The configuration a provider at `issuer` publishes: `endpoints`, and its own for the
    others."""
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/protocol/openid-connect/auth",
        "token_endpoint": f"{issuer}/protocol/openid-connect/token",
        "jwks_uri": f"{issuer}/protocol/openid-connect/certs",
        **endpoints,
    }


def _discovered(issuer: str, **endpoints: str) -> dict[str, Any]:
    """What the gateway takes from a provider at `issuer` that publishes `endpoints`."""
    published = _published(issuer, **endpoints)
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=published))
    with httpx2.Client(transport=transport) as http:
        return IssuerKeys(issuer, http).metadata()


@pytest.mark.parametrize("endpoint", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
@pytest.mark.parametrize(
    "url",
    [
        "http://sso.example.test/realms/acme/endpoint",
        "http://127.0.0.1:8080/realms/acme/endpoint",
        "ftp://sso.example.test/realms/acme/endpoint",
        "https:///realms/acme/endpoint",
        "https://[::1/realms/acme/endpoint",
        "https://sso.example.test:port/realms/acme/endpoint",
        "https://sso.example.test:70000/realms/acme/endpoint",
        "https://sso.example.test/realms/acme/end\u0001point",
        "https://sso.example.test/realms/acme/endpoint\u007f",
        "https://sso.example.test/realms/acme/end\npoint",
        "https://sso.example.test%xn--a/realms/acme/endpoint",
        " https://sso.example.test/realms/acme/endpoint",
    ],
)
def test_an_endpoint_the_provider_names_must_be_a_valid_https_url(endpoint: str, url: str) -> None:
    """Has an https issuer name one of its endpoints as plain http, as http to this machine, with
    another scheme, as https without a host, with an IPv6 address left open, with a port that is
    not a number from 0 to 65535, with a control character, with a host the HTTP client cannot
    read, or after a space, which the HTTP client reads as a relative URL. Checks the configuration
    is refused, saying an endpoint is not a valid https URL."""
    with pytest.raises(OidcError, match="not a valid https URL"):
        _discovered(ISSUER, **{endpoint: url})


@pytest.mark.parametrize(
    "token_endpoint",
    [
        "http://sso.example.test/realms/acme/protocol/openid-connect/token",
        "https://sso.example.test/realms/acme/protocol/openid-connect/to\u0001ken",
    ],
)
def test_a_sign_in_sends_no_secret_to_a_token_endpoint_it_refuses(
    tmp_path: Path, token_endpoint: str
) -> None:
    """Has the provider name its token endpoint as plain http, or with a control character the HTTP
    client refuses, then completes an operator's sign-in.

    Checks the sign-in is refused, saying an endpoint is not a valid https URL, and the gateway
    asked for the configuration and nothing else: the client secret was not sent.
    """
    published = _published(ISSUER, token_endpoint=token_endpoint)
    asked: list[str] = []

    def provider(request: httpx2.Request) -> httpx2.Response:
        asked.append(str(request.url))
        if str(request.url).endswith("/.well-known/openid-configuration"):
            return httpx2.Response(200, json=published)
        return httpx2.Response(404)

    client = OidcClient(_settings(tmp_path), transport=httpx2.MockTransport(provider))
    try:
        with pytest.raises(OidcError, match="not a valid https URL"):
            client.sign_in(code="code", code_verifier="verifier", nonce="nonce")
    finally:
        client.close()
    assert asked == [f"{ISSUER}/.well-known/openid-configuration"]


def test_a_provider_on_this_machine_may_name_endpoints_on_it_in_clear() -> None:
    """Has a provider at a loopback http issuer, as the development stack runs one, name its
    endpoints on loopback http, then name its token endpoint as http on another host, and then on
    loopback http after a space, which the HTTP client reads as a relative URL. Checks the first
    configuration is taken and the others refused."""
    local = "http://127.0.0.1:8080/realms/linear-local"
    assert _discovered(local) == _published(local)
    for token_endpoint in (
        "http://sso.example.test/realms/acme/token",
        f" {local}/protocol/openid-connect/token",
    ):
        with pytest.raises(OidcError, match="not a valid https URL"):
            _discovered(local, token_endpoint=token_endpoint)


@pytest.mark.parametrize("endpoint", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
def test_an_endpoint_the_http_client_cannot_read_is_503_and_not_a_server_error(
    tmp_path: Path, realm: FakeKeycloak, endpoint: str
) -> None:
    """Has the realm name one of its endpoints with a control character, which the HTTP client
    refuses, then presents a good token to a gateway that has no keys yet.

    Checks the MCP mount and the REST endpoints answer 503, as when the provider cannot be asked:
    the configuration is refused whole, whichever endpoint it names so.
    """
    token = _access_token(realm, str(uuid.uuid4()))
    realm.configuration[endpoint] = f"{ISSUER}/protocol/openid-connect/end\u0001point"
    app = gateway_app(_settings(tmp_path), realm=realm)
    with TestClient(app, base_url=PUBLIC_BASE_URL, raise_server_exceptions=False) as client:
        answers = [
            client.post("/mcp/", json={}, headers=bearer(token)),
            client.get("/meta", headers=bearer(token)),
        ]
    assert [answer.status_code for answer in answers] == [503, 503]
