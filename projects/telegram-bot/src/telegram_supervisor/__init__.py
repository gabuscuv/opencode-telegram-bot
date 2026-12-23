"""Telegram supervisor package exposing core configuration and task models.

Runtime modules provide SQLite persistence, the OpenCode HTTP/SSE client,
supervisor queues/dispatch/monitoring/recovery, and Telegram command handling.
"""

from telegram_supervisor.config import ProjectConfig, Settings
from telegram_supervisor.models import (
    TERMINAL_STATUSES,
    Task,
    TaskStatus,
    is_terminal,
)

__all__ = [
    "ProjectConfig",
    "Settings",
    "TERMINAL_STATUSES",
    "Task",
    "TaskStatus",
    "is_terminal",
]
