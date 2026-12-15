"""Runtime settings for the enterprise MCP proxy, read from the environment."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from proxy.integrations.linear.linear_config import LinearSettings


class ProxySettings(BaseSettings):
    """Environment-backed configuration. Everything that names a deployment is required."""

    model_config = SettingsConfigDict(
        frozen=True,
        populate_by_name=True,
        hide_input_in_errors=True,
        str_strip_whitespace=True,
        # Without this, a list-typed field is JSON-decoded straight from the environment and a
        # comma-separated value fails before any validator runs. The list fields here parse
        # their own text instead, so an operator writes `a,b` rather than `["a", "b"]`.
        enable_decoding=False,
    )

    # Where people and MCP clients reach the gateway. Approval links, the operator's cookies and
    # the OAuth resource identifier are all derived from it.
    public_base_url: str = Field(validation_alias="MCP_PUBLIC_BASE_URL", min_length=1)
    # The shared state of every replica.
    database_url: SecretStr = Field(validation_alias="MCP_DATABASE_URL")
    database_pool_size: int = Field(
        default=10, validation_alias="MCP_DATABASE_POOL_SIZE", gt=0, le=100
    )

    # The authorization server MCP clients get access tokens from, such as a Keycloak realm.
    oauth_issuer: str = Field(validation_alias="MCP_OAUTH_ISSUER")
    # The scope an access token must carry to call the gateway at all.
    oauth_scope: str = Field(
        default="linear-gateway",
        validation_alias="MCP_OAUTH_SCOPE",
        pattern=r"^[\x21\x23-\x5b\x5d-\x7e]+$",
    )
    # Operator sign-in through the organization's OpenID Connect provider. The same realm as the
    # agents' unless set: the operator role an agent's access token must not carry is that realm's.
    oidc_issuer: str | None = Field(default=None, validation_alias="MCP_OIDC_ISSUER")
    oidc_client_id: str = Field(validation_alias="MCP_OIDC_CLIENT_ID", min_length=1)
    oidc_client_secret: SecretStr = Field(validation_alias="MCP_OIDC_CLIENT_SECRET")
    # Where an operator's ID token and an agent's access token list roles, and the role that lets a
    # person decide, which an agent's token must not carry. Keycloak puts realm roles at
    # `realm_access.roles` once a mapper adds them to each token.
    oidc_role_claim: str = Field(
        default="realm_access.roles", validation_alias="MCP_OIDC_ROLE_CLAIM", min_length=1
    )
    oidc_operator_role: str = Field(
        default="linear-gateway-operator", validation_alias="MCP_OIDC_OPERATOR_ROLE", min_length=1
    )
    operator_session_secret: SecretStr = Field(validation_alias="MCP_OPERATOR_SESSION_SECRET")
    operator_session_seconds: int = Field(
        default=3600, validation_alias="MCP_OPERATOR_SESSION_SECONDS", gt=0, le=86400
    )
    # Seals the `requestState` a native approval pause gives an MCP client, so whichever replica
    # the client resumes on, a restarted one included, can open it. The same on every replica.
    request_state_secret: SecretStr = Field(validation_alias="MCP_REQUEST_STATE_SECRET")

    # An incoming webhook, such as Slack's, told about every operation that waits on an operator:
    # a proposal to decide, an approval Linear could not take, an outcome to reconcile.
    notify_webhook_url: SecretStr | None = Field(
        default=None, validation_alias="MCP_NOTIFY_WEBHOOK_URL"
    )
    approval_ttl_seconds: int = Field(
        default=600, validation_alias="MCP_APPROVAL_TTL_SECONDS", gt=0
    )
    # The MCP specification requires a server to rate limit tool invocations. One caller may
    # spend this many calls in a burst, refilled at the same rate per minute, across replicas.
    tool_calls_per_minute: int = Field(
        default=60, validation_alias="MCP_TOOL_CALLS_PER_MINUTE", gt=0
    )
    # The organization's own routing rules, in place of the built-in ones. Read once, at startup.
    policy_file: Path | None = Field(default=None, validation_alias="MCP_POLICY_FILE")
    # Further names and origins the gateway answers to besides its public address, such as a
    # name inside the cluster that a health check or a sidecar uses.
    extra_hosts: tuple[str, ...] = Field(default=(), validation_alias="MCP_EXTRA_HOSTS")
    extra_origins: tuple[str, ...] = Field(default=(), validation_alias="MCP_EXTRA_ORIGINS")

    linear: LinearSettings = Field(default_factory=LinearSettings)

    @field_validator("public_base_url")
    @classmethod
    def validate_public_base_url(cls, value: str) -> str:
        # Embedded in URL-mode elicitations that a human opens, and the approval path is appended
        # to it, so it must be a well-formed web origin that carries no credentials, query or
        # fragment for that path to be swallowed by. Nor a path: the operator's pages, their cookies
        # and the OAuth metadata are all at fixed paths from the root of the address.
        message = "MCP_PUBLIC_BASE_URL must be an https URL with a host (or loopback http to test)"
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018 - raises for a non-numeric or out-of-range port
        except ValueError:
            raise ValueError(message) from None
        if not (parts.scheme == "https" and parts.hostname) and not is_loopback_http(value):
            raise ValueError(message)
        if parts.username is not None or parts.password is not None:
            raise ValueError("MCP_PUBLIC_BASE_URL must not contain credentials")
        if parts.query or parts.fragment or "?" in value or "#" in value:
            raise ValueError("MCP_PUBLIC_BASE_URL must not contain a query or fragment")
        if parts.path.strip("/"):
            raise ValueError(
                "MCP_PUBLIC_BASE_URL must not contain a path; serve the gateway at the root of an "
                "address of its own"
            )
        return value.rstrip("/")

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        scheme = urlsplit(value.get_secret_value()).scheme
        if scheme not in ("postgresql", "postgres", "postgresql+psycopg"):
            raise ValueError("MCP_DATABASE_URL must be a postgresql:// URL")
        return value

    @field_validator("extra_hosts", "extra_origins", mode="before")
    @classmethod
    def split_comma_separated(cls, value: object) -> object:
        """Read one env var as a comma-separated list, rather than as a JSON array."""
        if isinstance(value, str):
            return tuple(entry.strip() for entry in value.split(",") if entry.strip())
        return value

    @field_validator("oidc_issuer", "notify_webhook_url", "policy_file", mode="before")
    @classmethod
    def blank_is_unset(cls, value: object) -> object:
        """An empty value is no value: Compose passes an unset variable through as `""`."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def oauth_resource(self) -> str:
        """The gateway's canonical resource identifier: what access tokens must be issued for."""
        return f"{self.public_base_url}/mcp"

    @property
    def operator_issuer(self) -> str:
        return self.oidc_issuer or self.oauth_issuer

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        """The `Host` values a request may carry: the public address's, and the extra ones."""
        return (urlsplit(self.public_base_url).netloc, *self.extra_hosts)

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        return (self.public_base_url, *self.extra_origins)

    @model_validator(mode="after")
    def validate_credentials(self) -> ProxySettings:
        validate_issuer(self.oauth_issuer, "MCP_OAUTH_ISSUER")
        validate_issuer(self.operator_issuer, "MCP_OIDC_ISSUER")
        session_secret = self.operator_session_secret.get_secret_value()
        if len(session_secret) < 32:  # noqa: PLR2004 - the shortest secret allowed
            raise ValueError("MCP_OPERATOR_SESSION_SECRET must have 32 or more characters")
        state_secret = self.request_state_secret.get_secret_value()
        if len(state_secret) < 32:  # noqa: PLR2004 - the shortest secret allowed
            raise ValueError("MCP_REQUEST_STATE_SECRET must have 32 or more characters")
        if self.notify_webhook_url is not None:
            webhook = self.notify_webhook_url.get_secret_value()
            parts = urlsplit(webhook)
            if not (parts.scheme == "https" and parts.hostname) and not is_loopback_http(webhook):
                # The URL carries the webhook's credential; it is not sent in the clear.
                raise ValueError("MCP_NOTIFY_WEBHOOK_URL must be an https URL")
        secrets = [
            session_secret,
            state_secret,
            self.oidc_client_secret.get_secret_value(),
            self.linear.client_secret.get_secret_value() if self.linear.client_secret else "",
        ]
        if len(set(secrets)) != len(secrets):
            raise ValueError("Linear, sign-in, session and request-state secrets must be distinct")
        return self


def validate_issuer(issuer: str, name: str) -> None:
    """An issuer is compared with what tokens name, character for character."""
    parts = urlsplit(issuer)
    if not (parts.scheme == "https" and parts.hostname) and not is_loopback_http(issuer):
        raise ValueError(f"{name} must be an https URL (or loopback http to test)")
    if issuer.endswith("/") or parts.query or parts.fragment:
        raise ValueError(f"{name} must be the issuer exactly, as tokens name it")


def is_loopback_http(url: str) -> bool:
    """Whether `url` is plain http to this machine, which a URL may be only to test."""
    parts = urlsplit(url)
    return parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}


def load_settings() -> ProxySettings:
    """Load and validate configuration without implicitly reading an env file."""
    return ProxySettings()
