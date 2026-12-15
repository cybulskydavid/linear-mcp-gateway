"""The gateway's Linear connection: which team, and the application it acts as."""

from __future__ import annotations

import re

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TEAM_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class LinearConnectionError(ValueError):
    """Invalid Linear connection settings with a message safe to display."""


def validate_linear_connection(
    team_id: str, client_id: str | None, client_secret: SecretStr | None
) -> tuple[str, SecretStr]:
    if not _TEAM_ID.fullmatch(team_id):
        raise LinearConnectionError("LINEAR_TEAM_ID must be a canonical UUID")
    client_id = (client_id or "").strip()
    if not client_id or client_secret is None or not client_secret.get_secret_value().strip():
        raise LinearConnectionError("Linear requires LINEAR_CLIENT_ID and LINEAR_CLIENT_SECRET")
    return client_id, client_secret


class LinearSettings(BaseSettings):
    """Read from `LINEAR_*`. The application authenticates with client credentials, and the gateway
    keeps to one team whatever else the application may reach."""

    model_config = SettingsConfigDict(
        env_prefix="LINEAR_", frozen=True, hide_input_in_errors=True, str_strip_whitespace=True
    )

    team_id: str = ""
    client_id: str | None = None
    client_secret: SecretStr | None = None

    @field_validator("client_id", "client_secret", mode="before")
    @classmethod
    def blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def validate_connection(self) -> LinearSettings:
        validate_linear_connection(self.team_id, self.client_id, self.client_secret)
        return self
