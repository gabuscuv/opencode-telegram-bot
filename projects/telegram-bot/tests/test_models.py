from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from telegram_supervisor.models import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    InvalidTaskTransitionError,
    Task,
    TaskStatus,
    is_terminal,
    is_valid_transition,
)

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def make_task(status: TaskStatus = TaskStatus.QUEUED, **overrides: object) -> Task:
    data: dict[str, object] = {
        "id": "task-1",
        "project_id": "blender",
        "requester_telegram_id": 101,
        "prompt": "Implement the requested change",
        "status": status,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return Task.model_validate(data)


def test_task_status_values_match_architecture() -> None:
    assert [status.value for status in TaskStatus] == [
        "QUEUED",
        "DISPATCHING",
        "RUNNING",
        "INTERRUPTING",
        "SUCCEEDED",
        "FAILED",
        "INTERRUPTED",
        "CANCELLED",
    ]


def test_terminal_states_and_single_transition_edges() -> None:
    assert (
        frozenset(
            {
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.INTERRUPTED,
                TaskStatus.CANCELLED,
            }
        )
        == TERMINAL_STATUSES
    )

    expected_edges = {
        (TaskStatus.QUEUED, TaskStatus.DISPATCHING),
        (TaskStatus.QUEUED, TaskStatus.CANCELLED),
        (TaskStatus.DISPATCHING, TaskStatus.RUNNING),
        (TaskStatus.DISPATCHING, TaskStatus.FAILED),
        (TaskStatus.DISPATCHING, TaskStatus.QUEUED),
        (TaskStatus.RUNNING, TaskStatus.SUCCEEDED),
        (TaskStatus.RUNNING, TaskStatus.FAILED),
        (TaskStatus.RUNNING, TaskStatus.INTERRUPTING),
        (TaskStatus.INTERRUPTING, TaskStatus.INTERRUPTED),
        (TaskStatus.INTERRUPTING, TaskStatus.RUNNING),
    }
    actual_edges = {
        (current, requested)
        for current, requested_states in ALLOWED_TRANSITIONS.items()
        for requested in requested_states
    }
    assert actual_edges == expected_edges


@pytest.mark.parametrize(
    ("current", "requested"),
    [
        (current, requested)
        for current, requested_states in ALLOWED_TRANSITIONS.items()
        for requested in requested_states
    ],
)
def test_valid_transitions_are_applied(
    current: TaskStatus,
    requested: TaskStatus,
) -> None:
    task = make_task(status=current)
    later = NOW + timedelta(seconds=5)

    result = task.transition_to(requested, at=later)

    assert result is task
    assert task.status is requested
    assert task.updated_at == later


def test_all_invalid_transitions_are_rejected() -> None:
    all_statuses = list(TaskStatus)
    for current in all_statuses:
        for requested in all_statuses:
            task = make_task(status=current)
            if is_valid_transition(current, requested):
                continue
            with pytest.raises(InvalidTaskTransitionError) as exc_info:
                task.transition_to(requested)
            assert exc_info.value.current is current
            assert exc_info.value.requested is requested
            assert task.status is current


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATUSES))
@pytest.mark.parametrize(
    "active",
    [
        TaskStatus.QUEUED,
        TaskStatus.DISPATCHING,
        TaskStatus.RUNNING,
        TaskStatus.INTERRUPTING,
    ],
)
def test_terminal_states_cannot_return_to_active_states(
    terminal: TaskStatus,
    active: TaskStatus,
) -> None:
    task = make_task(status=terminal)

    assert is_terminal(terminal)
    assert task.is_terminal
    with pytest.raises(InvalidTaskTransitionError):
        task.transition_to(active)


def test_is_terminal_helper() -> None:
    for status in TaskStatus:
        assert is_terminal(status) is (status in TERMINAL_STATUSES)
        assert status.is_terminal is (status in TERMINAL_STATUSES)


def test_task_creation_is_deterministic_with_explicit_id_and_time() -> None:
    task = Task.create(
        task_id="task-123",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Implement the requested change",
        now=NOW,
    )

    assert task.id == "task-123"
    assert task.status is TaskStatus.QUEUED
    assert task.created_at == NOW
    assert task.updated_at == NOW
    assert task.session_id is None
    assert task.outcome is None
    assert task.error is None
    assert not task.is_terminal


def test_task_creation_generates_unique_ids_and_utc_timestamps() -> None:
    first = Task.create(
        project_id="blender",
        requester_telegram_id=101,
        prompt="Implement the requested change",
    )
    second = Task.create(
        project_id="blender",
        requester_telegram_id=101,
        prompt="Implement the requested change",
    )

    assert first.id
    assert second.id
    assert first.id != second.id
    assert first.created_at.tzinfo is UTC
    assert first.updated_at.tzinfo is UTC


def test_task_timestamps_are_normalized_to_utc() -> None:
    offset_time = datetime(
        2026,
        1,
        2,
        5,
        4,
        5,
        tzinfo=timezone(timedelta(hours=2)),
    )
    task = Task.create(
        task_id="task-1",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Implement the requested change",
        now=offset_time,
    )

    assert task.created_at == NOW
    assert task.created_at.tzinfo is UTC
    assert task.updated_at == NOW


def test_task_rejects_naive_timestamps() -> None:
    naive = datetime(2026, 1, 2, 3, 4, 5)

    with pytest.raises(ValueError):
        Task.create(
            project_id="blender",
            requester_telegram_id=101,
            prompt="Implement the requested change",
            now=naive,
        )

    with pytest.raises(ValidationError):
        make_task(created_at=naive, updated_at=naive)


def test_task_transition_rejects_naive_or_early_timestamps() -> None:
    task = make_task()

    with pytest.raises(ValueError):
        task.transition_to(
            TaskStatus.DISPATCHING,
            at=datetime(2026, 1, 2, 3, 4, 6),
        )
    with pytest.raises(ValueError):
        task.transition_to(
            TaskStatus.DISPATCHING,
            at=NOW - timedelta(seconds=1),
        )
    assert task.status is TaskStatus.QUEUED


def test_task_transition_records_session_outcome_and_error() -> None:
    task = make_task()
    task.transition_to(TaskStatus.DISPATCHING, at=NOW + timedelta(seconds=1))
    task.transition_to(
        TaskStatus.RUNNING,
        at=NOW + timedelta(seconds=2),
        session_id="session-1",
    )
    task.transition_to(
        TaskStatus.SUCCEEDED,
        at=NOW + timedelta(seconds=3),
        outcome="completed",
    )

    assert task.status is TaskStatus.SUCCEEDED
    assert task.session_id == "session-1"
    assert task.outcome == "completed"
    assert task.is_terminal


def test_failed_transition_records_error() -> None:
    task = make_task(status=TaskStatus.DISPATCHING)

    task.transition_to(
        TaskStatus.FAILED,
        at=NOW + timedelta(seconds=1),
        error="dispatch rejected",
    )

    assert task.status is TaskStatus.FAILED
    assert task.error == "dispatch rejected"


@pytest.mark.parametrize(
    "overrides",
    [
        {"requester_telegram_id": 0},
        {"prompt": ""},
        {"prompt": "   "},
        {"id": "   "},
        {"project_id": ""},
        {"extra_field": True},
        {"updated_at": NOW - timedelta(seconds=1)},
    ],
)
def test_task_rejects_invalid_data(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_task(**overrides)
