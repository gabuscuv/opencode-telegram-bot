"""Application configuration loaded from environment variables."""

from __future__ import annotations

import json
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ProjectConfig(BaseModel):
    """Static configuration for one independently managed OpenCode project."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    base_url: HttpUrl
    username: str | None = Field(default=None, min_length=1)
    password: SecretStr | None = None
    default_model: str | None = Field(default=None, min_length=1)
    request_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    execution_timeout_seconds: float = Field(default=3600.0, gt=0, le=86_400)

    @field_validator("username", "default_model")
    @classmethod
    def _reject_blank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("password")
    @classmethod
    def _reject_empty_password(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("must not be empty")
        return value

    @model_validator(mode="after")
    def _validate_credentials_pair(self) -> Self:
        if (self.username is None) != (self.password is None):
            raise ValueError("username and password must be provided together")
        return self


class Settings(BaseSettings):
    """Supervisor settings loaded from process environment variables.

    Required environment variables:

    - ``TELEGRAM_BOT_TOKEN``
    - ``TELEGRAM_AUTHORIZED_USER_IDS`` (comma-separated positive integers)
    - ``OPENCODE_PROJECTS`` (JSON array of :class:`ProjectConfig` objects)
    """

    model_config = SettingsConfigDict(extra="ignore")

    telegram_bot_token: SecretStr
    telegram_authorized_user_ids: Annotated[list[int], NoDecode]
    opencode_projects: Annotated[list[ProjectConfig], NoDecode]
    supervisor_database_path: str = Field(default="supervisor.db", min_length=1)
    supervisor_proactive_session_notifications: bool = True
    supervisor_notification_include_summary: bool = False
    supervisor_notification_summary_max_chars: int = Field(default=500, ge=1, le=4000)

    @field_validator("telegram_bot_token")
    @classmethod
    def _reject_blank_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("telegram bot token must not be empty")
        return value

    @field_validator("supervisor_database_path")
    @classmethod
    def _reject_blank_database_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("database path must not be blank")
        return value

    @field_validator("telegram_authorized_user_ids", mode="before")
    @classmethod
    def _parse_authorized_user_ids(cls, value: object) -> object:
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            parts = [part.strip() for part in raw.split(",")]
            try:
                return [int(part) for part in parts]
            except ValueError as exc:
                raise ValueError(
                    "authorized Telegram user IDs must be comma-separated integers"
                ) from exc
        return value

    @field_validator("telegram_authorized_user_ids")
    @classmethod
    def _validate_authorized_user_ids(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("at least one authorized Telegram user ID is required")
        if any(user_id <= 0 for user_id in value):
            raise ValueError("authorized Telegram user IDs must be positive integers")
        if len(set(value)) != len(value):
            raise ValueError("authorized Telegram user IDs must be unique")
        return value

    @field_validator("opencode_projects", mode="before")
    @classmethod
    def _parse_projects(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("must be a valid JSON array") from exc
        return value

    @field_validator("opencode_projects")
    @classmethod
    def _validate_projects(cls, value: list[ProjectConfig]) -> list[ProjectConfig]:
        if not value:
            raise ValueError("at least one OpenCode project must be configured")
        project_ids = [project.id for project in value]
        if len(set(project_ids)) != len(project_ids):
            raise ValueError("project IDs must be unique")
        return value

    @property
    def database_path(self) -> str:
        """Alias for the SQLite task database path."""

        return self.supervisor_database_path

    @property
    def proactive_session_notifications(self) -> bool:
        """Whether proactive OpenCode session/execution notifications are enabled."""

        return self.supervisor_proactive_session_notifications

    @property
    def notification_include_summary(self) -> bool:
        """Whether completion notifications include a short final assistant summary."""

        return self.supervisor_notification_include_summary

    @property
    def notification_summary_max_chars(self) -> int:
        """Maximum character length of an included completion summary."""

        return self.supervisor_notification_summary_max_chars

    def safe_summary(self) -> str:
        """Return a log-safe summary containing no credentials."""

        project_ids = ", ".join(project.id for project in self.opencode_projects)
        return (
            f"authorized_users={len(self.telegram_authorized_user_ids)}; projects=[{project_ids}]"
        )
