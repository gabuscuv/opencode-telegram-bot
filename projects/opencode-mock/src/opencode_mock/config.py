"""Mock configuration loaded from environment variables or explicit settings."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum


class Scenario(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    SLOW = "slow"
    NEVER_COMPLETE = "never_complete"


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {raw!r}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be a boolean, got {raw!r}")


def _env_scenario(name: str, default: Scenario) -> Scenario:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return Scenario(raw.strip().lower())
    except ValueError as exc:
        allowed = ", ".join(item.value for item in Scenario)
        raise ValueError(f"{name} must be one of {allowed}, got {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for the mock application."""

    success_delay: float = 0.05
    failure_delay: float = 0.05
    slow_delay: float = 1.0
    enable_admin: bool = False
    default_scenario: Scenario = Scenario.SUCCESS
    version: str = "2.6.7"
    tmp_path: str = "/tmp/opencode"
    default_directory: str = "/tmp/opencode-mock"

    def __post_init__(self) -> None:
        for name in ("success_delay", "failure_delay", "slow_delay"):
            value = getattr(self, name)
            if value < 0:
                raise ValueError(f"{name} must be non-negative")

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            success_delay=_env_float("OPENCODE_MOCK_SUCCESS_DELAY", 0.05),
            failure_delay=_env_float("OPENCODE_MOCK_FAILURE_DELAY", 0.05),
            slow_delay=_env_float("OPENCODE_MOCK_SLOW_DELAY", 1.0),
            enable_admin=_env_bool("OPENCODE_MOCK_ENABLE_ADMIN", False),
            default_scenario=_env_scenario("OPENCODE_MOCK_DEFAULT_SCENARIO", Scenario.SUCCESS),
            version=os.environ.get("OPENCODE_MOCK_VERSION", "2.6.7"),
            tmp_path=os.environ.get("OPENCODE_MOCK_TMP_PATH", "/tmp/opencode"),
            default_directory=os.environ.get(
                "OPENCODE_MOCK_DEFAULT_DIRECTORY", "/tmp/opencode-mock"
            ),
        )
