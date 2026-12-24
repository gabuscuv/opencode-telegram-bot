"""Telegram inline callback data encoding and session action keyboards."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from telegram_supervisor.telegram_formatting import escape_html

CALLBACK_DATA_LIMIT = 64
_DIRECT_PREFIX = "s1"
_TOKEN_PREFIX = "sT"
_DIRECT_ACTIONS = frozenset({"inspect", "history"})


class CallbackDataError(ValueError):
    """Raised when Telegram callback data is invalid, oversized, or expired."""


@dataclass(frozen=True, slots=True)
class SessionCallbackTarget:
    action: Literal["inspect", "history"]
    project_id: str
    session_id: str


class SessionCallbackCodec:
    """Encode short direct callback data or bounded in-memory token references."""

    def __init__(self) -> None:
        self._token_targets: dict[str, SessionCallbackTarget] = {}

    def encode(
        self,
        action: Literal["inspect", "history"],
        project_id: str,
        session_id: str,
    ) -> str:
        if action not in _DIRECT_ACTIONS:
            raise CallbackDataError(f"Unsupported session callback action: {action!r}")
        if not isinstance(project_id, str) or not project_id:
            raise CallbackDataError("Callback project ID must not be empty")
        if not isinstance(session_id, str) or not session_id:
            raise CallbackDataError("Callback session ID must not be empty")
        direct = f"{_DIRECT_PREFIX}:{action}:{project_id}:{session_id}"
        if direct.isascii() and len(direct.encode("ascii")) <= CALLBACK_DATA_LIMIT:
            return direct
        digest = hashlib.sha256(f"{action}\0{project_id}\0{session_id}".encode()).hexdigest()
        token = digest[:24]
        target = SessionCallbackTarget(
            action=action,
            project_id=project_id,
            session_id=session_id,
        )
        # Extremely unlikely collision: resolve deterministically with more hex.
        attempt = 24
        while token in self._token_targets and self._token_targets[token] != target:
            attempt += 4
            if attempt > len(digest):
                raise CallbackDataError("Could not allocate callback token")
            token = digest[:attempt]
        self._token_targets[token] = target
        data = f"{_TOKEN_PREFIX}:{token}"
        if len(data.encode("ascii")) > CALLBACK_DATA_LIMIT:
            raise CallbackDataError("Callback token exceeds Telegram data limit")
        return data

    def decode(self, data: str | None) -> SessionCallbackTarget:
        if not isinstance(data, str) or not data:
            raise CallbackDataError("Callback data is missing")
        if len(data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
            raise CallbackDataError("Callback data exceeds 64-byte Telegram limit")
        if data.startswith(f"{_DIRECT_PREFIX}:"):
            parts = data.split(":", 3)
            if len(parts) != 4:
                raise CallbackDataError("Malformed direct session callback data")
            _prefix, action, project_id, session_id = parts
            if action not in _DIRECT_ACTIONS:
                raise CallbackDataError("Unknown session callback action")
            if not project_id or not session_id:
                raise CallbackDataError("Missing callback project or session")
            return SessionCallbackTarget(
                action=action,  # type: ignore[arg-type]
                project_id=project_id,
                session_id=session_id,
            )
        if data.startswith(f"{_TOKEN_PREFIX}:"):
            parts = data.split(":", 1)
            if len(parts) != 2 or not parts[1]:
                raise CallbackDataError("Malformed token session callback data")
            target = self._token_targets.get(parts[1])
            if target is None:
                raise CallbackDataError(
                    "Session action is no longer available; use /sessions to list sessions"
                )
            return target
        raise CallbackDataError("Unknown callback data format")


def build_session_keyboard(
    project_id: str,
    session_id: str,
    codec: SessionCallbackCodec,
) -> InlineKeyboardMarkup:
    """Build inline keyboard with Inspect session / Recent history buttons."""

    inspect_data = codec.encode("inspect", project_id, session_id)
    history_data = codec.encode("history", project_id, session_id)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Inspect session",
                    callback_data=inspect_data,
                ),
                InlineKeyboardButton(
                    "Recent history",
                    callback_data=history_data,
                ),
            ]
        ]
    )


def format_callback_error(message: str) -> str:
    """Escape a static callback error for Telegram HTML."""

    return escape_html(message)
