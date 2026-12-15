"""The gateway's configuration: read from the environment, refused when unsafe."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from proxy.settings import ProxySettings

REQUIRED = {
    "MCP_PUBLIC_BASE_URL": "https://gateway.example.com",
    "MCP_DATABASE_URL": "postgresql://proxy:db-password-marker@db.example.com:5432/proxy",
    "MCP_OAUTH_ISSUER": "https://sso.example.com/realms/acme",
    "MCP_OIDC_CLIENT_ID": "linear-gateway",
    "MCP_OIDC_CLIENT_SECRET": "oidc-secret-marker",
    "MCP_OPERATOR_SESSION_SECRET": "session-secret-marker-" + "x" * 20,
    "MCP_REQUEST_STATE_SECRET": "state-secret-marker-" + "z" * 20,
    "LINEAR_TEAM_ID": "6f1b8a2c-3d4e-4f50-8a61-7b8c9d0e1f2a",
    "LINEAR_CLIENT_ID": "linear-client",
    "LINEAR_CLIENT_SECRET": "linear-secret-marker",
}


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A complete production environment, and nothing else of the gateway's."""
    for name in os.environ:
        if name.startswith(("MCP_", "LINEAR_")):
            monkeypatch.delenv(name)
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.mark.parametrize(
    "name,value",
    [
        ("MCP_APPROVAL_TTL_SECONDS", "0"),
        ("MCP_APPROVAL_TTL_SECONDS", "-1"),
        ("MCP_APPROVAL_TTL_SECONDS", "not-an-integer"),
        ("MCP_TOOL_CALLS_PER_MINUTE", "0"),
        ("MCP_DATABASE_POOL_SIZE", "0"),
        ("MCP_DATABASE_URL", "sqlite:///./data/proxy-state.db"),
        ("MCP_OAUTH_ISSUER", "http://sso.example.com/realms/acme"),
        ("MCP_OAUTH_ISSUER", "https://sso.example.com/realms/acme/"),
        ("MCP_OIDC_ISSUER", "https://sso.example.com/realms/acme?x=1"),
        ("MCP_OPERATOR_SESSION_SECRET", "too-short"),
        ("MCP_REQUEST_STATE_SECRET", "too-short"),
        ("MCP_NOTIFY_WEBHOOK_URL", "http://hooks.example.com/services/T/B/x"),
        ("LINEAR_TEAM_ID", " "),
        ("LINEAR_TEAM_ID", "ENG"),
        ("MCP_PUBLIC_BASE_URL", "http://"),
        ("MCP_PUBLIC_BASE_URL", "http://gateway.example.com"),
        ("MCP_PUBLIC_BASE_URL", "https://[bad"),
        ("MCP_PUBLIC_BASE_URL", "http://localhost:notaport"),
        ("MCP_PUBLIC_BASE_URL", "ftp://example.com"),
        ("MCP_PUBLIC_BASE_URL", "https://user:secret@example.com"),
        ("MCP_PUBLIC_BASE_URL", "https://example.com?next=/x"),
        ("MCP_PUBLIC_BASE_URL", "https://example.com/#frag"),
        ("MCP_PUBLIC_BASE_URL", "https://example.com/gw"),
        ("MCP_PUBLIC_BASE_URL", "https://example.com/gw/"),
    ],
)
def test_invalid_environment_settings_fail_before_startup(environment, name, value):
    """Sets one malformed environment variable at a time and expects the settings to be refused.

    Covers non-positive and non-numeric limits, a database that is not PostgreSQL, issuers that
    are not exactly what tokens name, a short session or request-state secret, a webhook in the
    clear, a team that is not a UUID, and public base URLs that cannot carry the approval link.
    """
    environment.setenv(name, value)
    with pytest.raises(ValidationError):
        ProxySettings()


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_every_setting_that_names_the_deployment_is_required(environment, name: str):
    """Removes one required variable at a time and expects the settings to be refused: nothing
    falls back to a local default."""
    environment.delenv(name)
    with pytest.raises(ValidationError):
        ProxySettings()


def test_settings_parse_the_environment_and_redact_every_secret(environment):
    """Loads settings from the environment and checks values are parsed, while the database
    password and the sign-in, session, request-state and Linear secrets appear in neither `repr()`
    nor `model_dump_json()`."""
    environment.setenv("MCP_APPROVAL_TTL_SECONDS", "120")
    environment.setenv("MCP_NOTIFY_WEBHOOK_URL", "https://hooks.example.com/webhook-marker")
    settings = ProxySettings()

    assert settings.approval_ttl_seconds == 120
    assert settings.linear.team_id == REQUIRED["LINEAR_TEAM_ID"]
    assert settings.operator_issuer == REQUIRED["MCP_OAUTH_ISSUER"]
    assert settings.oauth_resource == "https://gateway.example.com/mcp"
    shown = repr(settings) + settings.model_dump_json()
    for marker in (
        "db-password-marker",
        "oidc-secret-marker",
        "session-secret-marker",
        "state-secret-marker",
    ):
        assert marker not in shown
    assert "linear-secret-marker" not in shown
    assert "webhook-marker" not in shown


@pytest.mark.parametrize(
    "value,expected",
    [
        ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
        ("https://proxy.example.com", "https://proxy.example.com"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_public_base_url_accepts_web_origins_and_drops_the_trailing_slash(
    environment, value, expected
):
    environment.setenv("MCP_PUBLIC_BASE_URL", value)
    assert ProxySettings().public_base_url == expected


def test_the_transport_allowlists_follow_the_public_address(environment):
    """Checks the gateway answers to its public address alone by default, and to the extra hosts
    and origins one comma-separated variable each adds, trimmed."""
    settings = ProxySettings()
    assert settings.allowed_hosts == ("gateway.example.com",)
    assert settings.allowed_origins == ("https://gateway.example.com",)

    environment.setenv("MCP_EXTRA_HOSTS", " proxy:8000 , gateway.internal ")
    environment.setenv("MCP_EXTRA_ORIGINS", "https://console.example.com")
    configured = ProxySettings()
    assert configured.allowed_hosts == ("gateway.example.com", "proxy:8000", "gateway.internal")
    assert configured.allowed_origins == (
        "https://gateway.example.com",
        "https://console.example.com",
    )


@pytest.mark.parametrize(
    "shared",
    [
        ("MCP_OPERATOR_SESSION_SECRET", "MCP_OIDC_CLIENT_SECRET"),
        ("MCP_OPERATOR_SESSION_SECRET", "LINEAR_CLIENT_SECRET"),
        ("MCP_OIDC_CLIENT_SECRET", "LINEAR_CLIENT_SECRET"),
        ("MCP_REQUEST_STATE_SECRET", "MCP_OPERATOR_SESSION_SECRET"),
        ("MCP_REQUEST_STATE_SECRET", "MCP_OIDC_CLIENT_SECRET"),
        ("MCP_REQUEST_STATE_SECRET", "LINEAR_CLIENT_SECRET"),
    ],
)
def test_one_secret_used_for_two_purposes_fails_closed(environment, shared: tuple[str, str]):
    """Gives two credentials the same value and expects the settings to be refused, so a leak of
    one cannot be used as the other."""
    value = "the-same-secret-" + "y" * 20
    for name in shared:
        environment.setenv(name, value)
    with pytest.raises(ValidationError):
        ProxySettings()


def test_empty_optional_variables_are_unset(environment):
    """Sets the optional issuer, webhook and policy file to empty strings, as Compose passes an
    unset variable, and checks each reads as not configured."""
    for name in ("MCP_OIDC_ISSUER", "MCP_NOTIFY_WEBHOOK_URL", "MCP_POLICY_FILE"):
        environment.setenv(name, "")
    settings = ProxySettings()
    assert settings.oidc_issuer is None
    assert settings.notify_webhook_url is None
    assert settings.policy_file is None


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"MCP_TOOL_CALLS_PER_MINUTE": "97", "MCP_APPROVAL_TTL_SECONDS": "123"},
    ],
    ids=["defaults", "overrides"],
)
def test_the_dev_compose_passes_the_documented_limits_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, overrides: dict[str, str]
) -> None:
    """Resolves the development Compose with and without the limits set in the shell.

    Checks the gateway receives the documented defaults, or the values the shell set.
    """
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose is not installed")
    version = subprocess.run(
        [docker, "compose", "version"], capture_output=True, timeout=15, check=False
    )
    if version.returncode != 0:
        pytest.skip("Docker Compose is not available")

    fields = ProxySettings.model_fields
    defaults = {
        "MCP_TOOL_CALLS_PER_MINUTE": str(fields["tool_calls_per_minute"].default),
        "MCP_APPROVAL_TTL_SECONDS": str(fields["approval_ttl_seconds"].default),
    }
    for name in defaults:
        monkeypatch.delenv(name, raising=False)
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)

    # Ignore any developer-local .env without starting containers or talking to the daemon; the
    # secrets the file requires are stand-ins, since only the resolved configuration is read.
    env_file = tmp_path / "compose.env"
    required = (
        "POSTGRES_PASSWORD",
        "GATEWAY_PASSWORD",
        "KC_LOCAL_PASSWORD",
        "MCP_OIDC_CLIENT_SECRET",
        "DEV_USER_PASSWORD",
        "MCP_OPERATOR_SESSION_SECRET",
        "MCP_REQUEST_STATE_SECRET",
        "LINEAR_TEAM_ID",
        "LINEAR_CLIENT_ID",
        "LINEAR_CLIENT_SECRET",
    )
    env_file.write_text("".join(f"{name}=stand-in-{n}\n" for n, name in enumerate(required)))
    compose = Path(__file__).parents[3] / "dev" / "compose.yaml"
    command = [docker, "compose", "--env-file", str(env_file), "-f", str(compose)]
    config = subprocess.run(
        [*command, "config", "--format", "json"],
        check=True,
        capture_output=True,
        timeout=30,
    )
    proxy_env = json.loads(config.stdout)["services"]["proxy"]["environment"]
    assert {name: proxy_env.get(name) for name in defaults} == defaults | overrides
