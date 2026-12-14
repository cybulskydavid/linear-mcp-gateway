"""Operator sign-in through the organization's OpenID Connect provider, such as Keycloak.

The gateway is a confidential client using the authorization code flow with PKCE. It trusts an ID
token only after checking its signature against the provider's published keys, its issuer, its
audience, its expiry and the nonce this sign-in sent. The operator's identity is the provider's
`sub`, which stays the same across renames, and the right to decide is a role the provider grants.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx2
import jwt

from proxy.observability.outbound import outbound_client, traced_request
from proxy.settings import ProxySettings, is_loopback_http

_logger = logging.getLogger(__name__)

# Asymmetric only: a symmetric algorithm would let anyone holding a client secret sign tokens.
_ALGORITHMS = ["RS256", "PS256", "ES256"]
# The kind of key each of them signs with: its `kty`, and for an elliptic curve its `crv`.
_KEY_KINDS = {"RS256": ("RSA", None), "PS256": ("RSA", None), "ES256": ("EC", "P-256")}
_LEEWAY_SECONDS = 30


class OidcError(Exception):
    """A sign-in the gateway refuses. The message is safe to show the person signing in."""


def _secure(url: str, *, issuer: str) -> bool:
    """Whether the gateway may call `url`, an endpoint `issuer` names: an https URL with a host, or
    loopback http when the issuer is loopback http itself, as the gateway's HTTP client reads it,
    with a port from 0 to 65535."""
    try:
        # The client's own reading, so that a URL it would refuse when called is refused here,
        # where the refusal is a page or a 503: `urlsplit` lets control characters through, and
        # drops a leading space the client keeps. Reading a host that is not valid IDNA raises.
        parsed = httpx2.URL(url)
        scheme, host = parsed.scheme, parsed.host
        # Read only to fail here: the client takes any port that is a number, 70000 as well.
        _ = urlsplit(url).port
    except (httpx2.InvalidURL, ValueError):
        return False
    if scheme == "https" and host:
        return True
    return scheme == "http" and is_loopback_http(url) and is_loopback_http(issuer)


@dataclass(frozen=True)
class OperatorPrincipal:
    """An operator signed in through the provider, and their session's form token.

    The subject, with the provider that vouches for it, is what decisions are filed under; the name
    is only there for people reading the trail.
    """

    subject: str
    name: str
    csrf: str


def pkce_pair() -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def claim_at(claims: dict[str, Any], path: str) -> Any:
    """The value at a dotted claim path, such as `realm_access.roles`, or None."""
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


# A key the provider has withdrawn is trusted for at most this long while the provider answers: past
# it, the set is fetched again even for a key id it holds.
KEYS_MAX_AGE_SECONDS = 600.0
# While the provider cannot be reached, the last set is used until it is this old, so that a short
# outage does not stop every agent. Past it nothing is trusted until the provider answers.
KEYS_STALE_LIMIT_SECONDS = 3600.0
_KEY_REFRESH_INTERVAL_SECONDS = 60.0
# Until there is a first set there is nothing to serve from, so it is asked for more often.
_FIRST_KEYS_INTERVAL_SECONDS = 5.0


class ProviderUnavailable(OidcError):
    """The provider's keys could not be fetched, and none fetched before are recent enough."""

    def __init__(self) -> None:
        super().__init__("The identity provider could not be reached.")


@dataclass(frozen=True)
class _SigningKey:
    """A published key the provider declares for signatures, and what it said about it."""

    kid: str | None
    kty: str
    crv: str | None
    alg: str | None
    key: Any

    def signs(self, alg: Any) -> bool:
        """Whether a token signed with `alg` may be checked with this key.

        The algorithm has to be one the gateway accepts, the one the key declares if it declares
        one, and one for its kind of key: an RSA key checks no curve's signature.
        """
        if not isinstance(alg, str) or alg not in _KEY_KINDS or self.alg not in (None, alg):
            return False
        kty, crv = _KEY_KINDS[alg]
        return self.kty == kty and (crv is None or self.crv == crv)


def _signing_keys(key_set: Any) -> list[_SigningKey]:
    """The keys in a published set this gateway can verify signatures with.

    A key published for encryption (`use` other than `sig`), or for operations other than
    verifying (`key_ops` without `verify`), is not one, even when a token names its id. A set of
    none is an answer like any other: the provider has withdrawn them all. The library's own key
    set raises for it, which would pass for a provider that did not answer.
    """
    if not isinstance(key_set, dict) or not isinstance(key_set.get("keys"), list):
        raise ValueError("not a key set")
    keys = []
    for published in key_set["keys"]:
        if not isinstance(published, dict) or published.get("use", "sig") != "sig":
            continue
        operations = published.get("key_ops", ["verify"])
        if not isinstance(operations, list) or "verify" not in operations:
            continue
        try:
            key = jwt.PyJWK(published)
        except (jwt.PyJWTError, AttributeError, TypeError, ValueError):
            continue
        alg, crv = published.get("alg"), published.get("crv")
        keys.append(
            _SigningKey(
                kid=key.key_id,
                kty=str(published.get("kty")),
                crv=crv if isinstance(crv, str) else None,
                alg=alg if isinstance(alg, str) else None,
                key=key.key,
            )
        )
    return keys


class IssuerKeys:
    """One issuer's published configuration and signing keys, fetched on first use.

    The set is fetched again when it is `KEYS_MAX_AGE_SECONDS` old, or when a token names a key id
    it does not hold, which is what a rotation looks like from here. Either way at most once a
    minute: a stream of tokens with made-up key ids cannot turn every request into a call to the
    provider. One request fetches; the others go on with the set there is, if it can serve them.
    """

    def __init__(
        self,
        issuer: str,
        http: httpx2.Client,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._issuer = issuer
        self._http = http
        self._clock = clock
        self._metadata: dict[str, Any] | None = None
        # Replaced as one value, so a reader never pairs one set with another's age.
        self._fetched: tuple[list[_SigningKey], float] | None = None
        self._attempted_at = float("-inf")
        self._fetching = threading.Lock()

    def metadata(self) -> dict[str, Any]:
        return self._metadata or self._discover()

    def _discover(self) -> dict[str, Any]:
        try:
            response = traced_request(
                self._http,
                "GET",
                f"{self._issuer}/.well-known/openid-configuration",
                span_name="identity_provider.discovery",
            )
            response.raise_for_status()
            metadata = response.json()
        except (httpx2.HTTPError, ValueError):
            raise ProviderUnavailable() from None
        # The issuer the provider names must be the one configured, or its tokens could never be
        # checked against it.
        if not isinstance(metadata, dict) or metadata.get("issuer") != self._issuer:
            raise OidcError("The identity provider describes a different issuer.")
        for endpoint in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not isinstance(metadata.get(endpoint), str):
                raise OidcError("The identity provider's configuration is incomplete.")
            # The token endpoint receives the client secret, and the key set says which tokens
            # are trusted: neither may travel in clear. An issuer on loopback http, which the
            # settings allow only to test, may name endpoints on loopback http too.
            if not _secure(metadata[endpoint], issuer=self._issuer):
                raise OidcError(
                    "The identity provider's configuration names an endpoint that is not a valid "
                    "https URL."
                )
        self._metadata = metadata
        return metadata

    def verify(self, token: str, *, audience: str, required: Sequence[str]) -> dict[str, Any]:
        """The claims of a token this issuer signed for `audience`, which have not expired.

        Raises `jwt.PyJWTError` or `ValueError` for a token that is not one, and
        `ProviderUnavailable` when the issuer's keys are not known.
        """
        # The header is read before the signature only to choose the key to check it with: `kid`
        # has to name a key the issuer publishes for signatures, and `alg` one that key signs
        # with, out of `_KEY_KINDS`. Nothing else in the token is used until jwt.decode has
        # verified the signature, the issuer, the audience and the expiry, so Sonar's S5659
        # (a token used unverified) does not apply.
        header = jwt.get_unverified_header(token)  # NOSONAR
        alg = header.get("alg")
        return jwt.decode(
            token,
            key=self.signing_key(header.get("kid"), alg),
            # Only the algorithm the key was chosen for, so the token cannot name another.
            algorithms=[alg],
            audience=audience,
            issuer=self._issuer,
            leeway=_LEEWAY_SECONDS,
            options={"require": list(required)},
        )

    def signing_key(self, kid: str | None, alg: Any) -> Any:
        """The issuer's signing key for `kid`, for a token signed with `alg`.

        `ValueError` when it publishes no signing key by that id, or one that does not sign with
        `alg`; `ProviderUnavailable` when what it publishes is not known.
        """
        can_go_on = self._usable() and self._find(kid) is not None
        # A fetch under way may bring what this request needs: after a rotation, many name the new
        # key at once, and only the first of them fetches.
        wanted = self._fetch_is_due(kid) or (not can_go_on and self._fetching.locked())
        if wanted and self._fetching.acquire(blocking=not can_go_on):
            try:
                # Another request may have fetched while this one waited.
                if self._fetch_is_due(kid):
                    self._fetch()
            finally:
                self._fetching.release()
        if not self._usable():
            raise ProviderUnavailable()
        key = self._find(kid)
        if key is None:
            raise ValueError("unknown signing key")
        if not key.signs(alg):
            raise ValueError("the signing key does not sign with the token's algorithm")
        return key.key

    def _age(self) -> float:
        return float("inf") if self._fetched is None else self._clock() - self._fetched[1]

    def _usable(self) -> bool:
        return self._age() < KEYS_STALE_LIMIT_SECONDS

    def _find(self, kid: str | None) -> Any:
        if self._fetched is None:
            return None
        return next((key for key in self._fetched[0] if key.kid == kid), None)

    def _fetch_is_due(self, kid: str | None) -> bool:
        wanted = self._age() >= KEYS_MAX_AGE_SECONDS or self._find(kid) is None
        interval = (
            _FIRST_KEYS_INTERVAL_SECONDS if self._fetched is None else _KEY_REFRESH_INTERVAL_SECONDS
        )
        return wanted and self._clock() - self._attempted_at >= interval

    def _fetch(self) -> None:
        """Replace the set, or keep the one there is when the provider does not answer."""
        self._attempted_at = self._clock()
        try:
            # Discovered again as well, because the keys may be published somewhere else by now.
            response = traced_request(
                self._http,
                "GET",
                self._discover()["jwks_uri"],
                span_name="identity_provider.jwks",
            )
            response.raise_for_status()
            self._fetched = (_signing_keys(response.json()), self._clock())
        except (httpx2.HTTPError, OidcError, ValueError) as exc:
            _logger.warning(
                "Could not fetch the identity provider's keys exception_type=%s keys_age=%s",
                type(exc).__name__,
                "none" if self._fetched is None else round(self._age()),
            )


class OidcClient:
    """Talks to one provider: discovery, the authorization redirect, and the code exchange."""

    def __init__(self, settings: ProxySettings, transport: httpx2.BaseTransport | None = None):
        self._issuer = settings.operator_issuer
        self._client_id = settings.oidc_client_id
        self._client_secret = settings.oidc_client_secret.get_secret_value()
        self._role_claim = settings.oidc_role_claim
        self._operator_role = settings.oidc_operator_role
        self.redirect_uri = f"{settings.public_base_url}/operator/callback"
        self._http = outbound_client(10.0, transport=transport)
        self._provider = IssuerKeys(self._issuer, self._http)

    def close(self) -> None:
        self._http.close()

    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": self.redirect_uri,
                "scope": "openid profile email",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{self._discover()['authorization_endpoint']}?{query}"

    def sign_in(self, *, code: str, code_verifier: str, nonce: str) -> OperatorPrincipal:
        """Exchange the code, verify the ID token, and return the operator it proves.

        Raises `OidcError` for anything the gateway will not accept, the missing role included.
        """
        try:
            response = traced_request(
                self._http,
                "POST",
                self._discover()["token_endpoint"],
                span_name="identity_provider.token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": code_verifier,
                },
                auth=(self._client_id, self._client_secret),
            )
            response.raise_for_status()
            id_token = response.json()["id_token"]
        except (httpx2.HTTPError, ValueError, KeyError, TypeError):
            raise OidcError("The identity provider did not complete the sign-in.") from None
        claims = self._verified_claims(id_token)
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OidcError("The sign-in did not match the one this browser started.")
        roles = claim_at(claims, self._role_claim)
        if not isinstance(roles, list) or self._operator_role not in roles:
            raise OidcError("This account is not allowed to decide on proposals.")
        name = next(
            (
                str(claims[key])
                for key in ("preferred_username", "email", "name")
                if isinstance(claims.get(key), str) and claims[key]
            ),
            str(claims["sub"]),
        )
        return OperatorPrincipal(
            subject=str(claims["sub"]), name=name, csrf=secrets.token_urlsafe(32)
        )

    def _verified_claims(self, id_token: str) -> dict[str, Any]:
        try:
            claims = self._provider.verify(
                id_token,
                audience=self._client_id,
                required=("exp", "iat", "iss", "aud", "sub", "nonce"),
            )
        except (jwt.PyJWTError, httpx2.HTTPError, ValueError, KeyError):
            raise OidcError("The identity provider's token could not be verified.") from None
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        if len(audiences) > 1 and claims.get("azp") != self._client_id:
            raise OidcError("The identity provider's token was issued to another client.")
        return claims

    def _discover(self) -> dict[str, Any]:
        return self._provider.metadata()
