"""Persistent deduplication state for proactive OpenCode session notifications."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from os import PathLike


class NotificationStateError(RuntimeError):
    """Raised when proactive notification dedup state cannot be read/written."""


class NotificationStateStore:
    """Small SQLite store recording claimed notification keys per project."""

    def __init__(self, database_path: str | PathLike[str]) -> None:
        resolved = database_path if isinstance(database_path, str) else str(database_path)
        if not resolved.strip():
            raise ValueError("notification database path must not be blank")
        self._database_path = resolved
        self._connection: sqlite3.Connection | None = None

    @property
    def database_path(self) -> str:
        return self._database_path

    def _ensure_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            try:
                connection = sqlite3.connect(self._database_path, timeout=5.0)
            except sqlite3.Error as exc:
                raise NotificationStateError(
                    f"Failed to open notification state database: {exc}"
                ) from exc
            self._connection = connection
        return self._connection

    def initialize(self) -> None:
        connection = self._ensure_connection()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_notifications (
                    project_id TEXT NOT NULL,
                    notification_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, notification_key)
                )
                """
            )
            connection.commit()
        except sqlite3.Error as exc:
            raise NotificationStateError(
                f"Failed to initialize notification state database: {exc}"
            ) from exc

    def claim(self, project_id: str, notification_key: str) -> bool:
        """Atomically record a notification key; return True only on first claim."""

        connection = self._ensure_connection()
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO processed_notifications (
                    project_id, notification_key, created_at
                ) VALUES (?, ?, ?)
                """,
                (project_id, notification_key, datetime.now(UTC).isoformat()),
            )
            connection.commit()
        except sqlite3.Error as exc:
            raise NotificationStateError(
                f"Failed to persist notification key for project {project_id}: {exc}"
            ) from exc
        return cursor.rowcount > 0

    def is_claimed(self, project_id: str, notification_key: str) -> bool:
        connection = self._ensure_connection()
        try:
            row = connection.execute(
                """
                SELECT 1 FROM processed_notifications
                WHERE project_id = ? AND notification_key = ?
                """,
                (project_id, notification_key),
            ).fetchone()
        except sqlite3.Error as exc:
            raise NotificationStateError(
                f"Failed to read notification key for project {project_id}: {exc}"
            ) from exc
        return row is not None

    def close(self) -> None:
        if self._connection is None:
            return
        try:
            self._connection.close()
        except sqlite3.Error as exc:
            raise NotificationStateError(
                f"Failed to close notification state database: {exc}"
            ) from exc
        finally:
            self._connection = None
