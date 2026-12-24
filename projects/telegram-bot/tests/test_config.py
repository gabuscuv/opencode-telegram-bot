from __future__ import annotations

import json

import pytest
from pydantic import SecretStr, ValidationError

from telegram_supervisor.config import ProjectConfig, Settings

TOKEN = "telegram-secret-token-value"
PASSWORD = "opencode-secret-password"


def make_project(**overrides: object) -> ProjectConfig:
    data: dict[str, object] = {
        "id": "blender",
        "base_url": "http://opencode-blender:4096",
    }
    data.update(overrides)
    return ProjectConfig.model_validate(data)


def make_settings(**overrides: object) -> Settings:
    data: dict[str, object] = {
        "telegram_bot_token": TOKEN,
        "telegram_authorized_user_ids": [101, 202],
        "opencode_projects": [
            make_project(),
            make_project(id="dotnet", base_url="http://opencode-dotnet:4096"),
        ],
    }
    data.update(overrides)
    return Settings(**data)


def test_project_config_validates_and_masks_password() -> None:
    project = make_project(username="opencode", password=PASSWORD)

    assert project.id == "blender"
    assert str(project.base_url).startswith("http://opencode-blender:4096")
    assert isinstance(project.password, SecretStr)
    assert PASSWORD not in repr(project)
    assert PASSWORD not in str(project)


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": "Blender"},
        {"id": ""},
        {"base_url": "not-a-url"},
        {"username": "only-user"},
        {"password": PASSWORD},
        {"request_timeout_seconds": 0},
        {"execution_timeout_seconds": -1},
        {"username": "   ", "password": PASSWORD},
        {"unexpected": "value"},
    ],
)
def test_project_config_rejects_invalid_values(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_project(**overrides)


def test_settings_validate_and_do_not_expose_secrets() -> None:
    settings = make_settings(
        opencode_projects=[
            make_project(username="opencode", password=PASSWORD),
            make_project(id="dotnet", base_url="http://opencode-dotnet:4096"),
        ]
    )

    assert settings.telegram_bot_token.get_secret_value() == TOKEN
    assert settings.telegram_authorized_user_ids == [101, 202]
    assert [project.id for project in settings.opencode_projects] == ["blender", "dotnet"]

    rendered = f"{settings!r}\n{settings}"
    assert TOKEN not in rendered
    assert PASSWORD not in rendered
    assert settings.safe_summary() == "authorized_users=2; projects=[blender, dotnet]"
    assert TOKEN not in settings.safe_summary()
    assert PASSWORD not in settings.safe_summary()


def test_settings_load_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    projects = [
        {
            "id": "blender",
            "base_url": "http://opencode-blender:4096",
            "username": "opencode",
            "password": PASSWORD,
            "default_model": "test-model",
            "request_timeout_seconds": 15,
            "execution_timeout_seconds": 120,
        }
    ]
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101, 202")
    monkeypatch.setenv("OPENCODE_PROJECTS", json.dumps(projects))

    settings = Settings()

    assert settings.telegram_bot_token.get_secret_value() == TOKEN
    assert settings.telegram_authorized_user_ids == [101, 202]
    assert len(settings.opencode_projects) == 1
    project = settings.opencode_projects[0]
    assert project.id == "blender"
    assert project.username == "opencode"
    assert project.password is not None
    assert project.password.get_secret_value() == PASSWORD
    assert project.default_model == "test-model"
    assert project.request_timeout_seconds == 15
    assert project.execution_timeout_seconds == 120
    assert PASSWORD not in repr(settings)


def test_settings_require_bot_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101")
    monkeypatch.setenv(
        "OPENCODE_PROJECTS",
        json.dumps([{"id": "blender", "base_url": "http://opencode-blender:4096"}]),
    )

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    assert "telegram_bot_token" in str(exc_info.value)


def test_settings_reject_blank_bot_token() -> None:
    with pytest.raises(ValidationError):
        make_settings(telegram_bot_token="   ")


@pytest.mark.parametrize(
    "raw_ids",
    ["", "101,abc", "0", "-5", "101,101"],
)
def test_settings_reject_invalid_authorized_user_ids(raw_ids: str) -> None:
    with pytest.raises(ValidationError):
        Settings(
            telegram_bot_token=TOKEN,
            telegram_authorized_user_ids=raw_ids,
            opencode_projects=[make_project()],
        )


@pytest.mark.parametrize(
    "project_data",
    [
        [],
        '{"id": "blender"}',
        "not-json",
        json.dumps(
            [
                {"id": "blender", "base_url": "http://opencode-blender:4096"},
                {"id": "blender", "base_url": "http://opencode-dotnet:4096"},
            ]
        ),
        json.dumps(
            [
                {
                    "id": "blender",
                    "base_url": "http://opencode-blender:4096",
                    "username": "opencode",
                }
            ]
        ),
    ],
)
def test_settings_reject_invalid_projects(
    monkeypatch: pytest.MonkeyPatch,
    project_data: list[object] | str,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101")
    monkeypatch.setenv(
        "OPENCODE_PROJECTS",
        project_data if isinstance(project_data, str) else json.dumps(project_data),
    )

    with pytest.raises(ValidationError):
        Settings()


def test_settings_support_multiple_projects() -> None:
    settings = make_settings()

    assert [project.id for project in settings.opencode_projects] == ["blender", "dotnet"]


def test_proactive_session_notifications_setting_defaults_and_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_settings().proactive_session_notifications is True
    assert (
        make_settings(
            supervisor_proactive_session_notifications=False
        ).proactive_session_notifications
        is False
    )

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101")
    monkeypatch.setenv(
        "OPENCODE_PROJECTS",
        json.dumps([{"id": "blender", "base_url": "http://opencode-blender:4096"}]),
    )
    monkeypatch.setenv("SUPERVISOR_PROACTIVE_SESSION_NOTIFICATIONS", "false")
    settings = Settings()
    assert settings.proactive_session_notifications is False
    assert settings.notification_include_summary is False
    assert settings.notification_summary_max_chars == 500


def test_completion_summary_preferences_validate_and_load_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_settings().notification_include_summary is False
    assert make_settings().notification_summary_max_chars == 500
    configured = make_settings(
        supervisor_notification_include_summary=True,
        supervisor_notification_summary_max_chars=240,
    )
    assert configured.notification_include_summary is True
    assert configured.notification_summary_max_chars == 240

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101")
    monkeypatch.setenv(
        "OPENCODE_PROJECTS",
        json.dumps([{"id": "blender", "base_url": "http://opencode-blender:4096"}]),
    )
    monkeypatch.setenv("SUPERVISOR_NOTIFICATION_INCLUDE_SUMMARY", "true")
    monkeypatch.setenv("SUPERVISOR_NOTIFICATION_SUMMARY_MAX_CHARS", "180")
    env_settings = Settings()
    assert env_settings.notification_include_summary is True
    assert env_settings.notification_summary_max_chars == 180

    with pytest.raises(ValidationError):
        make_settings(supervisor_notification_summary_max_chars=0)
