from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.persistence import TaskStore, TaskStoreError

BASE_TIME = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def make_task(task_id: str, *, project_id: str = "blender", offset: int = 0) -> Task:
    return Task.create(
        task_id=task_id,
        project_id=project_id,
        requester_telegram_id=101,
        prompt=f"Prompt for {task_id}",
        now=BASE_TIME + timedelta(seconds=offset),
    )


def test_round_trip_persists_all_task_fields(tmp_path: Path) -> None:
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    task = make_task("task-success")
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_1")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(
        TaskStatus.SUCCEEDED,
        outcome="succeeded",
        result="assistant reply text",
    )
    store.upsert(task)

    loaded = store.get(task.id)

    assert loaded is not None
    assert loaded == task
    assert loaded.status is TaskStatus.SUCCEEDED
    assert loaded.session_id == "ses_1"
    assert loaded.outcome == "succeeded"
    assert loaded.result == "assistant reply text"
    assert loaded.created_at.tzinfo is not None
    assert loaded.updated_at.tzinfo is not None
    assert store.list_non_terminal() == []
    store.close()


def test_round_trip_persists_failure_error(tmp_path: Path) -> None:
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    task = make_task("task-failure")
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_fail")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(
        TaskStatus.FAILED,
        outcome="failed",
        error="mock_failure: Mock execution failed",
    )
    store.upsert(task)

    loaded = store.get(task.id)

    assert loaded is not None
    assert loaded.status is TaskStatus.FAILED
    assert loaded.outcome == "failed"
    assert loaded.error == "mock_failure: Mock execution failed"
    assert loaded.result is None
    store.close()


def test_upsert_updates_existing_task(tmp_path: Path) -> None:
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    task = make_task("task-update")
    store.upsert(task)

    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_update")
    store.upsert(task)
    task.transition_to(TaskStatus.RUNNING)
    store.upsert(task)

    loaded = store.get(task.id)
    assert loaded is not None
    assert loaded.status is TaskStatus.RUNNING
    assert loaded.session_id == "ses_update"
    assert loaded.outcome is None
    assert len(store.list_tasks()) == 1
    store.close()


def test_list_filters_and_ordering(tmp_path: Path) -> None:
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    first = make_task("task-a", offset=0)
    second = make_task("task-b", offset=1)
    third = make_task("task-other", project_id="dotnet", offset=2)
    second.transition_to(TaskStatus.DISPATCHING)
    second.attach_session("ses_b")
    second.transition_to(TaskStatus.RUNNING)
    for task in (first, second, third):
        store.upsert(task)

    assert [task.id for task in store.list_tasks()] == [
        "task-a",
        "task-b",
        "task-other",
    ]
    assert [task.id for task in store.list_tasks(status=TaskStatus.RUNNING)] == ["task-b"]
    assert [task.id for task in store.list_tasks(project_id="dotnet")] == ["task-other"]
    assert [task.id for task in store.list_non_terminal()] == [
        "task-a",
        "task-b",
        "task-other",
    ]

    first.transition_to(TaskStatus.CANCELLED, outcome="cancelled")
    store.upsert(first)
    assert [task.id for task in store.list_non_terminal()] == ["task-b", "task-other"]
    store.close()


def test_in_memory_store_and_idempotent_initialize() -> None:
    store = TaskStore(":memory:")
    store.initialize()
    store.initialize()
    task = make_task("task-memory")
    store.upsert(task)

    loaded = store.get(task.id)
    assert loaded is not None
    assert loaded.id == "task-memory"
    store.close()


def test_store_errors_are_explicit(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        TaskStore("   ")
    with pytest.raises(TaskStoreError):
        TaskStore(str(tmp_path / "missing" / "tasks.db"))

    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    task = make_task("task-closed")
    store.upsert(task)
    store.close()
    store.close()
    with pytest.raises(TaskStoreError):
        store.get(task.id)
    with pytest.raises(TaskStoreError):
        store.upsert(task)


def test_task_attach_session_and_result_transition() -> None:
    task = make_task("task-model")
    assert task.result is None
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_model")
    assert task.session_id == "ses_model"
    with pytest.raises(ValueError):
        task.attach_session("   ")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(
        TaskStatus.SUCCEEDED,
        outcome="succeeded",
        result="final answer",
    )
    assert task.result == "final answer"
