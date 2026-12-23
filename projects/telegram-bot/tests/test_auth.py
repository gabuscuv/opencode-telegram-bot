from __future__ import annotations

import pytest

from telegram_supervisor.auth import TelegramAuthorization, UnauthorizedUserError
from telegram_supervisor.config import ProjectConfig, Settings


def test_authorized_user_is_accepted() -> None:
    authorization = TelegramAuthorization([101, 202])

    assert authorization.is_authorized(101)
    assert authorization.is_authorized(202)
    assert authorization.allowed_user_ids == frozenset({101, 202})
    authorization.require_authorized(101)


@pytest.mark.parametrize("user_id", [999, 0, -1, None, True])
def test_unknown_or_missing_user_is_rejected(user_id: int | None) -> None:
    authorization = TelegramAuthorization([101])

    assert not authorization.is_authorized(user_id)
    with pytest.raises(UnauthorizedUserError) as exc_info:
        authorization.require_authorized(user_id)
    assert exc_info.value.user_id == user_id


def test_empty_allowlist_denies_everyone() -> None:
    authorization = TelegramAuthorization([])

    assert not authorization.is_authorized(101)
    with pytest.raises(UnauthorizedUserError):
        authorization.require_authorized(101)


def test_authorization_from_settings() -> None:
    settings = Settings(
        telegram_bot_token="token",
        telegram_authorized_user_ids=[301, 302],
        opencode_projects=[ProjectConfig(id="blender", base_url="http://opencode-blender:4096")],
    )

    authorization = TelegramAuthorization.from_settings(settings)

    assert authorization.is_authorized(301)
    assert authorization.is_authorized(302)
    assert not authorization.is_authorized(303)


@pytest.mark.parametrize("invalid_ids", [[0], [-1], [True]])
def test_authorization_rejects_invalid_allowed_ids(invalid_ids: list[int]) -> None:
    with pytest.raises(ValueError):
        TelegramAuthorization(invalid_ids)
