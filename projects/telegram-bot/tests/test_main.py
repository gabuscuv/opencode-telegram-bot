from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from telegram_supervisor.main import main

TOKEN = "telegram-secret-token-value"
PASSWORD = "opencode-secret-password"


def set_valid_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_AUTHORIZED_USER_IDS", "101")
    monkeypatch.setenv(
        "OPENCODE_PROJECTS",
        '[{"id":"blender","base_url":"http://opencode-blender:4096",'
        '"username":"opencode","password":"' + PASSWORD + '"}]',
    )


def test_main_help_does_not_require_configuration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])

    assert exc_info.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_check_config_reports_safe_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_valid_environment(monkeypatch)

    exit_code = main(["--check-config"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Configuration valid" in captured.out
    assert "projects=[blender]" in captured.out
    assert TOKEN not in captured.out
    assert PASSWORD not in captured.out
    assert TOKEN not in captured.err
    assert PASSWORD not in captured.err


def test_default_invocation_starts_bot_without_network(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_DATABASE_PATH", str(tmp_path / "tasks.db"))
    calls: list[tuple[object, object]] = []

    def fake_run_bot(settings: object, supervisor: object) -> None:
        calls.append((settings, supervisor))

    monkeypatch.setattr("telegram_supervisor.main.run_bot", fake_run_bot)

    exit_code = main([])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Configuration valid" in captured.out
    assert TOKEN not in captured.out + captured.err
    assert PASSWORD not in captured.out + captured.err
    assert len(calls) == 1
    settings, supervisor = calls[0]
    assert settings is not None
    assert supervisor is not None
    assert supervisor.list_projects() == ["blender"]  # type: ignore[attr-defined]


def test_missing_configuration_returns_error_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)

    exit_code = main(["--check-config"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Invalid configuration" in captured.err
    assert "telegram_authorized_user_ids" in captured.err
    assert TOKEN not in captured.out + captured.err


def test_module_help_runs_without_configuration() -> None:
    env = os.environ.copy()
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_AUTHORIZED_USER_IDS",
        "OPENCODE_PROJECTS",
    ):
        env.pop(name, None)

    result = subprocess.run(
        [sys.executable, "-m", "telegram_supervisor.main", "--help"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0
    assert "usage:" in result.stdout
