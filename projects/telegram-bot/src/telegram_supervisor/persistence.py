"""SQLite persistence for task metadata."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime
from os import PathLike

from telegram_supervisor.models import TERMINAL_STATUSES, Task, TaskStatus


class TaskStoreError(RuntimeError):
    """Raised when task persistence fails."""


class TaskStore:
    """Small synchronous SQLite store for :class:`Task` records."""

    def __init__(self, database_path: str | PathLike[str]) -> None:
        resolved_path = database_path if isinstance(database_path, str) else str(database_path)
        if not resolved_path.strip():
            raise ValueError("database path must not be blank")
        self._database_path = resolved_path
        self._closed = False
        try:
            self._connection = sqlite3.connect(resolved_path)
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to open task database: {exc}") from exc
        self._connection.row_factory = sqlite3.Row

    @property
    def database_path(self) -> str:
        return self._database_path

    def _ensure_open(self) -> sqlite3.Connection:
        if self._closed:
            raise TaskStoreError("Task store is closed")
        return self._connection

    def initialize(self) -> None:
        """Create the task table if needed. Safe to call repeatedly."""

        connection = self._ensure_open()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    requester_telegram_id INTEGER NOT NULL,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    session_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    outcome TEXT,
                    error TEXT,
                    result TEXT,
                    completion_report TEXT,
                    failure_stage TEXT
                )
                """
            )
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "completion_report" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN completion_report TEXT")
            if "failure_stage" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN failure_stage TEXT")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
            connection.commit()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to initialize task database: {exc}") from exc

    def upsert(self, task: Task) -> None:
        """Insert or update all task fields."""

        connection = self._ensure_open()
        try:
            connection.execute(
                """
                INSERT INTO tasks (
                    id, project_id, requester_telegram_id, prompt, status,
                    session_id, created_at, updated_at, outcome, error, result,
                    completion_report, failure_stage
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    project_id = excluded.project_id,
                    requester_telegram_id = excluded.requester_telegram_id,
                    prompt = excluded.prompt,
                    status = excluded.status,
                    session_id = excluded.session_id,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at,
                    outcome = excluded.outcome,
                    error = excluded.error,
                    result = excluded.result,
                    completion_report = excluded.completion_report,
                    failure_stage = excluded.failure_stage
                """,
                (
                    task.id,
                    task.project_id,
                    task.requester_telegram_id,
                    task.prompt,
                    task.status.value,
                    task.session_id,
                    task.created_at.isoformat(),
                    task.updated_at.isoformat(),
                    task.outcome,
                    task.error,
                    task.result,
                    task.completion_report,
                    task.failure_stage,
                ),
            )
            connection.commit()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to persist task {task.id}: {exc}") from exc

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        try:
            return Task.model_validate(
                {
                    "id": row["id"],
                    "project_id": row["project_id"],
                    "requester_telegram_id": row["requester_telegram_id"],
                    "prompt": row["prompt"],
                    "status": row["status"],
                    "session_id": row["session_id"],
                    "created_at": datetime.fromisoformat(row["created_at"]),
                    "updated_at": datetime.fromisoformat(row["updated_at"]),
                    "outcome": row["outcome"],
                    "error": row["error"],
                    "result": row["result"],
                    "completion_report": row["completion_report"],
                    "failure_stage": row["failure_stage"],
                }
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise TaskStoreError(f"Failed to load persisted task record: {exc}") from exc

    def get(self, task_id: str) -> Task | None:
        connection = self._ensure_open()
        try:
            row = connection.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to load task {task_id}: {exc}") from exc
        return self._row_to_task(row) if row is not None else None

    def list_tasks(
        self,
        *,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[Task]:
        connection = self._ensure_open()
        clauses: list[str] = []
        parameters: list[str] = []
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status.value)
        if project_id is not None:
            clauses.append("project_id = ?")
            parameters.append(project_id)
        query = "SELECT * FROM tasks"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at ASC, id ASC"
        try:
            rows: Iterable[sqlite3.Row] = connection.execute(query, parameters).fetchall()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to list tasks: {exc}") from exc
        return [self._row_to_task(row) for row in rows]

    def list_non_terminal(self) -> list[Task]:
        connection = self._ensure_open()
        placeholders = ", ".join("?" for _ in TERMINAL_STATUSES)
        terminal_values = sorted(status.value for status in TERMINAL_STATUSES)
        try:
            rows = connection.execute(
                f"SELECT * FROM tasks WHERE status NOT IN ({placeholders}) "
                "ORDER BY created_at ASC, id ASC",
                terminal_values,
            ).fetchall()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to list non-terminal tasks: {exc}") from exc
        return [self._row_to_task(row) for row in rows]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._connection.close()
        except sqlite3.Error as exc:
            raise TaskStoreError(f"Failed to close task database: {exc}") from exc
