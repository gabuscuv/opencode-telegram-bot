from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_supervisor_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_AUTHORIZED_USER_IDS",
        "OPENCODE_PROJECTS",
    ):
        monkeypatch.delenv(name, raising=False)
