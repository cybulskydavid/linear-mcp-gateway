"""Client-credentials authentication for the gateway's Linear application."""

from __future__ import annotations

import threading
from collections.abc import Callable

import httpx2
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from proxy.integrations.linear.errors import LinearRefusedCredential, LinearUnavailable
from proxy.observability.outbound import traced_request

_TOKEN_URL = "https://api.linear.app/oauth/token"
# What the gateway does in Linear and nothing more: read issues, and create them. Every process of
# one application must ask for the same set, because Linear revokes its tokens when it changes.
_APP_SCOPES = "read,issues:create"
_RENEW_MARGIN_SECONDS = 24 * 3600


class _TokenResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    # RFC 6750, section 2.1 defines the syntax for Bearer credentials in the header.
    access_token: str = Field(pattern=r"\A[A-Za-z0-9._~+/-]+=*\z", repr=False)
    expires_in: float = Field(gt=0, allow_inf_nan=False)
    token_type: str = Field(default="Bearer", pattern=r"(?i)\Abearer\z")

    @field_validator("expires_in", mode="before")
    @classmethod
    def reject_boolean_lifetime(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("token lifetime must be a number of seconds")
        return value


class LinearAppToken:
    """Cache the app's Bearer credentials and serialize renewal across threads."""

    def __init__(
        self,
        client: httpx2.Client,
        client_id: str,
        client_secret: SecretStr,
        clock: Callable[[], float],
    ) -> None:
        self._client = client
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._lock = threading.Lock()
        self._authorization: str | None = None
        self._renew_at = 0.0

    def authorization(self, *, rejected: str | None = None) -> str:
        with self._lock:
            if rejected is not None and self._authorization == rejected:
                self._authorization = None
            if self._authorization is None or self._clock() >= self._renew_at:
                self._authorization = self._fetch()
            return self._authorization

    def _fetch(self) -> str:
        try:
            response = traced_request(
                self._client,
                "POST",
                _TOKEN_URL,
                span_name="linear.oauth.token",
                data={"grant_type": "client_credentials", "scope": _APP_SCOPES},
                auth=(self._client_id, self._client_secret.get_secret_value()),
            )
            # OAuth answers an unknown client with either (RFC 6749, 5.2).
            if response.status_code in (400, 401):
                raise LinearRefusedCredential()
            response.raise_for_status()
            token = _TokenResponse.model_validate_json(response.content)
        except (httpx2.HTTPError, ValidationError):
            # Nothing about the failure is quoted: the request carried the client secret.
            raise LinearUnavailable() from None
        lifetime = token.expires_in
        self._renew_at = self._clock() + lifetime - min(_RENEW_MARGIN_SECONDS, lifetime / 10)
        return f"Bearer {token.access_token}"
