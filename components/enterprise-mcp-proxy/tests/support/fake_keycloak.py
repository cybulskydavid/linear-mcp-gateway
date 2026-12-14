"""A Keycloak realm for tests, served through the gateway's identity transport.

Real RSA keys and real signed tokens: access tokens for agents, as Keycloak issues them to an MCP
client whose scope adds the gateway to the audience, and ID tokens for operators, from a token
endpoint that checks the PKCE verifier against the challenge the gateway sent.
"""

from __future__ import annotations

import base64
import hashlib
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from proxy.identity.persons import person_name

ISSUER = "https://sso.example.test/realms/acme"
CLIENT_ID = "linear-gateway"
CLIENT_SECRET = "gateway-client-secret"
OPERATOR_ROLE = "linear-gateway-operator"
PUBLIC_BASE_URL = "http://localhost:8000"
RESOURCE = f"{PUBLIC_BASE_URL}/mcp"

# Who the tests' agents and operators are, unless a test says otherwise. Different subjects, so
# an operator is never refused as the person behind the agent.
AGENT_SUBJECT = "agent"
OPERATOR_SUBJECT = "operator"
AGENT_ID = person_name("oauth", ISSUER, AGENT_SUBJECT)
OPERATOR_ID = person_name("oidc", ISSUER, OPERATOR_SUBJECT)

# Generating a key takes a while, so realms that need none of their own share one.
_SHARED_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeKeycloak:
    """One realm: discovery, its signing keys, and a token endpoint for authorization codes."""

    def __init__(self, issuer: str = ISSUER, *, key: Any = None) -> None:
        self.issuer = issuer
        self.key = key or _SHARED_KEY
        self.subject = OPERATOR_SUBJECT
        # Changes to the signing key as the realm publishes it; a value of None leaves a member out.
        self.published: dict[str, Any] = {}
        # Changes to the configuration as the realm publishes it.
        self.configuration: dict[str, Any] = {}
        self._codes: dict[str, tuple[str, str, dict[str, Any], Any]] = {}

    def access_token(
        self,
        subject: str = AGENT_SUBJECT,
        *,
        key: Any = None,
        algorithm: str = "RS256",
        **claims: Any,
    ) -> str:
        """An access token as the realm issues it for an MCP client that holds the gateway's scope.

        `claims` override what it says, a `kid` among them; `key` signs it with another key, under
        `algorithm`.
        """
        kid = claims.pop("kid", "realm-key")
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "aud": [RESOURCE, "account"],
            "azp": "claude-code",
            "sub": subject,
            "typ": "Bearer",
            "scope": "openid linear-gateway",
            "realm_access": {"roles": ["default-roles-acme", "offline_access"]},
            "iat": now,
            "exp": now + 300,
            **claims,
        }
        return jwt.encode(payload, key or self.key, algorithm=algorithm, headers={"kid": kid})

    def authorize(self, location: str, *, key: Any = None, **claims: Any) -> tuple[str, str]:
        """Plays the browser at the realm's login page; returns the code and state it sends back.

        `claims` override what the ID token will say; `key` signs it with another key.
        """
        query = parse_qs(urlsplit(location).query)
        assert query["client_id"] == [CLIENT_ID] and query["code_challenge_method"] == ["S256"]
        code = uuid.uuid4().hex
        self._codes[code] = (query["nonce"][0], query["code_challenge"][0], claims, key)
        return code, query["state"][0]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/protocol/openid-connect/auth",
                    "token_endpoint": f"{self.issuer}/protocol/openid-connect/token",
                    "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
                    **self.configuration,
                },
            )
        if url == f"{self.issuer}/protocol/openid-connect/certs":
            jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            published = {**jwk, "kid": "realm-key", "alg": "RS256", **self.published}
            published = {name: value for name, value in published.items() if value is not None}
            return httpx2.Response(200, json={"keys": [published]})
        if url == f"{self.issuer}/protocol/openid-connect/token":
            return self._token(request)
        return httpx2.Response(404)

    def _token(self, request: httpx2.Request) -> httpx2.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        credentials = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        assert request.headers["Authorization"] == f"Basic {credentials}"
        nonce, challenge, claims, key = self._codes.pop(form["code"])
        verifier_digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        expected = base64.urlsafe_b64encode(verifier_digest).rstrip(b"=").decode()
        if expected != challenge:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        token_claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "sub": self.subject,
            "preferred_username": self.subject,
            "iat": now,
            "exp": now + 300,
            "nonce": nonce,
            "realm_access": {"roles": [OPERATOR_ROLE, "offline_access"]},
            **claims,
        }
        id_token = jwt.encode(
            token_claims, key or self.key, algorithm="RS256", headers={"kid": "realm-key"}
        )
        return httpx2.Response(200, json={"id_token": id_token, "token_type": "Bearer"})


# The realm every gateway built by the helpers trusts, unless a test gives it another.
REALM = FakeKeycloak()
