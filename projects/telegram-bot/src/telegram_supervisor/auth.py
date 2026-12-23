"""Telegram user authorization without network or Telegram client side effects."""

from __future__ import annotations

from collections.abc import Iterable

from telegram_supervisor.config import Settings


class UnauthorizedUserError(PermissionError):
    """Raised when a Telegram user is missing or not on the allowlist."""

    def __init__(self, user_id: int | None) -> None:
        self.user_id = user_id
        super().__init__("Telegram user is not authorized")


class TelegramAuthorization:
    """Explicit allowlist check for Telegram user IDs."""

    def __init__(self, allowed_user_ids: Iterable[int]) -> None:
        ids = frozenset(allowed_user_ids)
        for user_id in ids:
            if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
                raise ValueError("authorized Telegram user IDs must be positive integers")
        self._allowed_user_ids = ids

    @classmethod
    def from_settings(cls, settings: Settings) -> TelegramAuthorization:
        return cls(settings.telegram_authorized_user_ids)

    @property
    def allowed_user_ids(self) -> frozenset[int]:
        return self._allowed_user_ids

    def is_authorized(self, user_id: int | None) -> bool:
        if user_id is None or isinstance(user_id, bool) or not isinstance(user_id, int):
            return False
        return user_id in self._allowed_user_ids

    def require_authorized(self, user_id: int | None) -> None:
        if not self.is_authorized(user_id):
            raise UnauthorizedUserError(user_id)
