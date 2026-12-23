"""Internal project and task models with explicit lifecycle validation."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TaskStatus(StrEnum):
    """Task lifecycle states from the architecture document."""

    QUEUED = "QUEUED"
    DISPATCHING = "DISPATCHING"
    RUNNING = "RUNNING"
    INTERRUPTING = "INTERRUPTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.INTERRUPTED,
        TaskStatus.CANCELLED,
    }
)

ALLOWED_TRANSITIONS: Mapping[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.QUEUED: frozenset({TaskStatus.DISPATCHING, TaskStatus.CANCELLED}),
    TaskStatus.DISPATCHING: frozenset({TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.QUEUED}),
    TaskStatus.RUNNING: frozenset(
        {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.INTERRUPTING}
    ),
    TaskStatus.INTERRUPTING: frozenset({TaskStatus.INTERRUPTED, TaskStatus.RUNNING}),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.INTERRUPTED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


def is_terminal(status: TaskStatus) -> bool:
    """Return whether a task status is terminal."""

    return status in TERMINAL_STATUSES


def is_valid_transition(current: TaskStatus, requested: TaskStatus) -> bool:
    """Return whether ``current -> requested`` is allowed by the lifecycle."""

    return requested in ALLOWED_TRANSITIONS[current]


class InvalidTaskTransitionError(ValueError):
    """Raised when a task lifecycle transition is not permitted."""

    def __init__(self, current: TaskStatus, requested: TaskStatus) -> None:
        self.current = current
        self.requested = requested
        super().__init__(f"Invalid task transition: {current.value} -> {requested.value}")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC)


class Task(BaseModel):
    """Tracked user-requested task."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    requester_telegram_id: int = Field(gt=0)
    prompt: str = Field(min_length=1)
    status: TaskStatus = TaskStatus.QUEUED
    session_id: str | None = Field(default=None, min_length=1)
    created_at: datetime
    updated_at: datetime
    outcome: str | None = None
    error: str | None = None
    result: str | None = None
    completion_report: str | None = None
    failure_stage: str | None = None

    @field_validator("id", "project_id", "session_id", "prompt")
    @classmethod
    def _reject_blank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return _as_utc(value)

    @model_validator(mode="after")
    def _validate_timestamp_order(self) -> Task:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not be earlier than created_at")
        return self

    @classmethod
    def create(
        cls,
        *,
        project_id: str,
        requester_telegram_id: int,
        prompt: str,
        task_id: str | None = None,
        now: datetime | None = None,
    ) -> Task:
        """Create a new task in ``QUEUED`` state.

        Passing ``task_id`` and ``now`` makes creation deterministic for tests.
        """

        timestamp = now if now is not None else datetime.now(UTC)
        timestamp = _as_utc(timestamp)
        return cls(
            id=task_id if task_id is not None else uuid4().hex,
            project_id=project_id,
            requester_telegram_id=requester_telegram_id,
            prompt=prompt,
            status=TaskStatus.QUEUED,
            created_at=timestamp,
            updated_at=timestamp,
        )

    @property
    def is_terminal(self) -> bool:
        return is_terminal(self.status)

    def attach_session(self, session_id: str, *, at: datetime | None = None) -> Task:
        """Record the OpenCode session identifier before execution starts."""

        if not session_id.strip():
            raise ValueError("session_id must not be blank")
        timestamp = _as_utc(at) if at is not None else datetime.now(UTC)
        if timestamp < self.created_at:
            raise ValueError("updated_at must not be earlier than created_at")
        self.session_id = session_id
        self.updated_at = timestamp
        return self

    def transition_to(
        self,
        new_status: TaskStatus,
        *,
        at: datetime | None = None,
        session_id: str | None = None,
        outcome: str | None = None,
        error: str | None = None,
        result: str | None = None,
        completion_report: str | None = None,
        failure_stage: str | None = None,
    ) -> Task:
        """Apply a validated lifecycle transition and return the task."""

        if not is_valid_transition(self.status, new_status):
            raise InvalidTaskTransitionError(self.status, new_status)

        timestamp = _as_utc(at) if at is not None else datetime.now(UTC)
        if timestamp < self.created_at:
            raise ValueError("updated_at must not be earlier than created_at")

        updates: dict[str, Any] = {
            "status": new_status,
            "updated_at": timestamp,
        }
        if session_id is not None:
            updates["session_id"] = session_id
        if outcome is not None:
            updates["outcome"] = outcome
        if error is not None:
            updates["error"] = error
        if result is not None:
            updates["result"] = result
        if completion_report is not None:
            updates["completion_report"] = completion_report
        if failure_stage is not None:
            updates["failure_stage"] = failure_stage

        for field_name, field_value in updates.items():
            setattr(self, field_name, field_value)
        return self
