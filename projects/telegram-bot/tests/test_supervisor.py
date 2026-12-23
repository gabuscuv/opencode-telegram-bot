from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import OpenCodeConnectionError, OpenCodeTimeoutError
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.supervisor import (
    InterruptRequestError,
    InvalidTaskError,
    Supervisor,
    SupervisorStateError,
    TaskNotFoundError,
    TaskStateError,
    UnknownProjectError,
)
from tests.support import (
    FakeOpenCodeClient,
    FakeSession,
    make_project,
    make_store,
    wait_until,
)

PASSWORD = "supervisor-secret-password"
BASE_TIME = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def make_supervisor(
    tmp_path: Path,
    *,
    project_ids: tuple[str, ...] = ("blender",),
    client_factory: object | None = None,
    fake: FakeOpenCodeClient | None = None,
    on_task_change: object | None = None,
    store_path: Path | None = None,
) -> tuple[Supervisor, TaskStore]:
    projects = [
        make_project(
            project_id,
            password=PASSWORD if project_id == "blender" else None,
            username="opencode" if project_id == "blender" else None,
        )
        for project_id in project_ids
    ]
    store = make_store(str(store_path or (tmp_path / "tasks.db")))
    if client_factory is None:
        assert fake is not None

        def client_factory(_project: object) -> FakeOpenCodeClient:
            return fake

    supervisor = Supervisor(
        projects,
        store,
        client_factory=client_factory,
        on_task_change=on_task_change,
        reconnect_delay=0.01,
    )
    return supervisor, store


def task_transition_to(
    task: Task,
    target: TaskStatus,
    *,
    session_id: str | None = None,
) -> Task:
    if target is TaskStatus.QUEUED:
        return task
    task.transition_to(TaskStatus.DISPATCHING)
    if session_id is not None:
        task.attach_session(session_id)
    if target is TaskStatus.DISPATCHING:
        return task
    task.transition_to(TaskStatus.RUNNING)
    if target is TaskStatus.RUNNING:
        return task
    if target is TaskStatus.SUCCEEDED:
        task.transition_to(
            TaskStatus.SUCCEEDED,
            outcome="succeeded",
            result="persisted result",
        )
    elif target is TaskStatus.FAILED:
        task.transition_to(
            TaskStatus.FAILED,
            outcome="failed",
            error="persisted error",
        )
    elif target is TaskStatus.INTERRUPTING:
        task.transition_to(TaskStatus.INTERRUPTING)
    elif target is TaskStatus.INTERRUPTED:
        task.transition_to(TaskStatus.INTERRUPTING)
        task.transition_to(TaskStatus.INTERRUPTED, outcome="interrupted")
    elif target is TaskStatus.CANCELLED:
        raise ValueError("Cannot build cancelled task after dispatch")
    return task


async def test_submit_success_persists_and_completes(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        submitted = await supervisor.submit_task("blender", 101, "do the thing")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id, prompt = fake.prompt_calls[0]
        assert prompt == "do the thing"
        fake.complete_success(session_id, "assistant result")

        completed = await supervisor.wait_for_task(submitted.id, timeout=2.0)

        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.outcome == "succeeded"
        assert completed.result == "assistant result"
        assert completed.session_id == session_id
        assert completed.error is None
        assert len(fake.create_session_calls) == 1
        assert len(fake.prompt_calls) == 1
        persisted = supervisor.list_tasks(status=TaskStatus.SUCCEEDED)
        assert [task.id for task in persisted] == [submitted.id]


async def test_submit_validation_rejects_unknown_project_and_bad_input(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        with pytest.raises(UnknownProjectError) as unknown:
            await supervisor.submit_task("missing", 101, "prompt")
        assert unknown.value.available_projects == ("blender",)

        with pytest.raises(InvalidTaskError):
            await supervisor.submit_task("blender", 101, "   ")
        with pytest.raises(InvalidTaskError):
            await supervisor.submit_task("blender", 0, "prompt")

        assert supervisor.list_tasks() == []
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []


async def test_fifo_queue_and_per_project_serialization(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "first prompt")
        second = await supervisor.submit_task("blender", 101, "second prompt")
        third = await supervisor.submit_task("blender", 101, "third prompt")

        await wait_until(lambda: len(fake.prompt_calls) == 1)
        first_session = fake.prompt_calls[0][0]
        assert fake.prompt_calls == [(first_session, "first prompt")]
        assert len(fake.create_session_calls) == 1
        assert supervisor.get_task(second.id).status is TaskStatus.QUEUED
        assert supervisor.get_task(third.id).status is TaskStatus.QUEUED

        fake.complete_success(first_session, "one")
        await wait_until(lambda: len(fake.prompt_calls) == 2)
        second_session = fake.prompt_calls[1][0]
        assert fake.prompt_calls[1] == (second_session, "second prompt")
        assert len(fake.create_session_calls) == 2

        fake.complete_success(second_session, "two")
        await wait_until(lambda: len(fake.prompt_calls) == 3)
        third_session = fake.prompt_calls[2][0]
        assert fake.prompt_calls[2] == (third_session, "third prompt")
        fake.complete_success(third_session, "three")

        results = [
            await supervisor.wait_for_task(task.id, timeout=2.0) for task in (first, second, third)
        ]
        assert [task.result for task in results] == ["one", "two", "three"]
        assert [task.status for task in results] == [TaskStatus.SUCCEEDED] * 3
        assert len(fake.prompt_calls) == 3


async def test_concurrent_execution_across_projects(tmp_path: Path) -> None:
    fake_blender = FakeOpenCodeClient(name="blender")
    fake_dotnet = FakeOpenCodeClient(name="dotnet")
    clients = {"blender": fake_blender, "dotnet": fake_dotnet}
    supervisor, _store = make_supervisor(
        tmp_path,
        project_ids=("blender", "dotnet"),
        client_factory=lambda project: clients[project.id],
    )

    async with supervisor:
        blender_task = await supervisor.submit_task("blender", 101, "blender work")
        dotnet_task = await supervisor.submit_task("dotnet", 202, "dotnet work")

        await wait_until(
            lambda: len(fake_blender.prompt_calls) == 1 and len(fake_dotnet.prompt_calls) == 1
        )
        assert supervisor.get_task(blender_task.id).is_terminal is False
        assert supervisor.get_task(dotnet_task.id).is_terminal is False

        fake_blender.complete_success(fake_blender.prompt_calls[0][0], "blender done")
        fake_dotnet.complete_success(fake_dotnet.prompt_calls[0][0], "dotnet done")
        done_blender = await supervisor.wait_for_task(blender_task.id, timeout=2.0)
        done_dotnet = await supervisor.wait_for_task(dotnet_task.id, timeout=2.0)

        assert done_blender.result == "blender done"
        assert done_dotnet.result == "dotnet done"
        assert done_blender.status is TaskStatus.SUCCEEDED
        assert done_dotnet.status is TaskStatus.SUCCEEDED


async def test_prompt_failure_does_not_retry_and_next_task_runs(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    fake.prompt_errors.append(OpenCodeTimeoutError("POST /api/session/ses/prompt"))
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "will timeout")
        second = await supervisor.submit_task("blender", 101, "next task")

        failed = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert failed.status is TaskStatus.FAILED
        assert failed.error is not None
        assert "Prompt submission failed" in failed.error
        assert "OpenCodeTimeoutError" in failed.error
        assert fake.prompt_calls[0][1] == "will timeout"

        await wait_until(lambda: len(fake.prompt_calls) == 2)
        assert fake.prompt_calls[1][1] == "next task"
        assert fake.prompt_calls.count(fake.prompt_calls[0]) == 1
        fake.complete_success(fake.prompt_calls[1][0], "second done")

        completed = await supervisor.wait_for_task(second.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "second done"
        assert len(fake.prompt_calls) == 2


async def test_session_creation_failure_releases_slot(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    fake.create_session_errors.append(OpenCodeConnectionError("POST /api/session"))
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "first")
        second = await supervisor.submit_task("blender", 101, "second")

        failed = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert failed.status is TaskStatus.FAILED
        assert failed.error is not None
        assert "Session creation failed" in failed.error
        assert "OpenCodeConnectionError" in failed.error

        await wait_until(lambda: len(fake.prompt_calls) == 1)
        fake.complete_success(fake.prompt_calls[0][0], "ok")
        completed = await supervisor.wait_for_task(second.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert len(fake.create_session_calls) == 2


async def test_failure_event_sets_failed_status_and_error(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, project_ids=("blender", "dotnet"), fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "fail")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)
        fake.fail_session(session_id, include_started=False, error_message="exploded")

        failed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert failed.status is TaskStatus.FAILED
        assert failed.outcome == "failed"
        assert failed.error == "mock_failure: exploded"
        assert failed.result is None


async def test_interrupt_running_task_and_release_slot(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    fake.auto_complete_interrupt = False
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "never finishes")
        second = await supervisor.submit_task("blender", 101, "next after interrupt")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(first.id).status is TaskStatus.RUNNING)

        interrupting = await supervisor.request_interrupt(first.id)
        assert interrupting.status is TaskStatus.INTERRUPTING
        assert fake.interrupt_calls == [session_id]
        assert supervisor.get_task(second.id).status is TaskStatus.QUEUED
        assert len(fake.prompt_calls) == 1

        fake.emit_interrupted_event(session_id)
        interrupted = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert interrupted.status is TaskStatus.INTERRUPTED
        assert interrupted.outcome == "interrupted"

        await wait_until(lambda: len(fake.prompt_calls) == 2)
        fake.complete_success(fake.prompt_calls[1][0], "next done")
        completed = await supervisor.wait_for_task(second.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED


async def test_interrupt_false_reverts_to_running_and_keeps_monitoring(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    fake.interrupt_result = False
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "stay running")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)

        with pytest.raises(InterruptRequestError):
            await supervisor.request_interrupt(task.id)

        assert supervisor.get_task(task.id).status is TaskStatus.RUNNING
        assert len(fake.interrupt_calls) == 1
        fake.complete_success(session_id, "completed after failed interrupt", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "completed after failed interrupt"


async def test_interrupt_error_reverts_to_running_and_keeps_monitoring(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    fake.interrupt_errors.append(OpenCodeConnectionError("POST /api/interrupt"))
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "stay running")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)

        with pytest.raises(InterruptRequestError):
            await supervisor.request_interrupt(task.id)

        assert supervisor.get_task(task.id).status is TaskStatus.RUNNING
        fake.complete_success(session_id, "still succeeded", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "still succeeded"


async def test_external_interrupted_event_finalizes_running_task(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "external interrupt")
        await supervisor.submit_task("blender", 101, "next")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(first.id).status is TaskStatus.RUNNING)

        fake.emit_interrupted_event(session_id)
        interrupted = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert interrupted.status is TaskStatus.INTERRUPTED
        assert interrupted.outcome == "interrupted"

        await wait_until(lambda: len(fake.prompt_calls) == 2)
        assert fake.prompt_calls[1][1] == "next"


async def test_queued_cancellation_removes_task_without_dispatch(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "active")
        second = await supervisor.submit_task("blender", 101, "cancel me")
        third = await supervisor.submit_task("blender", 101, "after cancel")
        await wait_until(lambda: len(fake.prompt_calls) == 1)

        cancelled = await supervisor.cancel_task(second.id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert cancelled.outcome == "cancelled"
        assert supervisor.get_task(second.id).status is TaskStatus.CANCELLED

        fake.complete_success(fake.prompt_calls[0][0], "first done")
        await wait_until(lambda: len(fake.prompt_calls) == 2)
        assert fake.prompt_calls[1][1] == "after cancel"
        fake.complete_success(fake.prompt_calls[1][0], "third done")

        assert (
            await supervisor.wait_for_task(first.id, timeout=2.0)
        ).status is TaskStatus.SUCCEEDED
        assert (
            await supervisor.wait_for_task(third.id, timeout=2.0)
        ).status is TaskStatus.SUCCEEDED
        assert all(prompt != "cancel me" for _session, prompt in fake.prompt_calls)

        with pytest.raises(TaskStateError):
            await supervisor.cancel_task(first.id)
        with pytest.raises(TaskStateError):
            await supervisor.request_interrupt(first.id)
        with pytest.raises(TaskNotFoundError):
            await supervisor.cancel_task("missing-task")


async def test_dispatching_cancellation_is_rejected(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    fake.create_session_gate = asyncio.Event()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "dispatching")
        await wait_until(lambda: len(fake.create_session_calls) == 1)
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.DISPATCHING)
        with pytest.raises(TaskStateError):
            await supervisor.cancel_task(task.id)
        with pytest.raises(TaskStateError):
            await supervisor.request_interrupt(task.id)
        assert fake.create_session_gate is not None
        fake.create_session_gate.set()
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        fake.complete_success(fake.prompt_calls[0][0], "done")
        assert (await supervisor.wait_for_task(task.id, timeout=2.0)).status is TaskStatus.SUCCEEDED


async def test_stream_disconnect_reconciles_active_and_reconnects(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "disconnect test")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)

        fake.disconnect_streams()
        await wait_until(lambda: fake.subscribe_calls >= 2)
        assert supervisor.get_task(task.id).status is TaskStatus.RUNNING
        assert fake.get_session_calls
        assert fake.get_messages_calls

        fake.complete_success(session_id, "after reconnect", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "after reconnect"


async def test_stream_disconnect_reconciles_terminal_outcome(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "reconcile")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)
        session = fake.sessions[session_id]
        session.outcome = "succeeded"
        session.reply_text = "reconciled result"
        session.idle_outcome = "succeeded"

        fake.disconnect_streams()
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "reconciled result"


async def test_reconcile_failure_holds_slot_and_retries(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "reconcile retry")
        second = await supervisor.submit_task("blender", 101, "queued behind")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(first.id).status is TaskStatus.RUNNING)

        fake.get_session_always_error = OpenCodeConnectionError("GET /api/session/ses_fake_1")
        fake.disconnect_streams()
        await wait_until(lambda: len(fake.get_session_calls) >= 2)
        assert supervisor.get_task(first.id).status is TaskStatus.RUNNING
        assert supervisor.get_task(second.id).status is TaskStatus.QUEUED
        assert len(fake.prompt_calls) == 1

        fake.get_session_always_error = None
        await wait_until(lambda: fake.subscribe_calls >= 2)
        session = fake.sessions[session_id]
        session.outcome = "succeeded"
        session.reply_text = "recovered after retry"
        session.idle_outcome = "succeeded"
        fake.disconnect_streams()

        completed = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "recovered after retry"
        await wait_until(lambda: len(fake.prompt_calls) == 2)


async def test_callback_failure_and_secret_redaction(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    notifications: list[TaskStatus] = []

    async def failing_callback(task: Task) -> None:
        notifications.append(task.status)
        raise RuntimeError("callback failure")

    supervisor, _store = make_supervisor(
        tmp_path,
        fake=fake,
        on_task_change=failing_callback,
    )

    async with supervisor:
        fake.prompt_errors.append(RuntimeError(f"boom {PASSWORD}"))
        first = await supervisor.submit_task("blender", 101, "secret failure")
        failed = await supervisor.wait_for_task(first.id, timeout=2.0)
        assert failed.status is TaskStatus.FAILED
        assert failed.error is not None
        assert PASSWORD not in failed.error
        assert "***" in failed.error

        second = await supervisor.submit_task("blender", 101, "after callback failure")
        await wait_until(lambda: len(fake.prompt_calls) == 2)
        fake.complete_success(fake.prompt_calls[1][0], "ok")
        completed = await supervisor.wait_for_task(second.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert TaskStatus.FAILED in notifications
        assert TaskStatus.SUCCEEDED in notifications


async def test_shutdown_cancels_workers_and_preserves_active_task(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    db_path = tmp_path / "tasks.db"
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    await supervisor.start()
    active = await supervisor.submit_task("blender", 101, "active on shutdown")
    queued = await supervisor.submit_task("blender", 101, "queued at shutdown")
    await wait_until(lambda: len(fake.prompt_calls) == 1)
    session_id = fake.prompt_calls[0][0]
    fake.emit_event(session_id, "session.execution.started")
    await wait_until(lambda: supervisor.get_task(active.id).status is TaskStatus.RUNNING)

    await supervisor.shutdown()
    await asyncio.sleep(0)

    assert fake.closed is True
    assert fake.closed_streams >= 1
    assert not [
        task for task in asyncio.all_tasks() if task.get_name().startswith("supervisor-worker-")
    ]
    with pytest.raises(SupervisorStateError):
        await supervisor.start()

    reopened = TaskStore(str(db_path))
    reopened.initialize()
    active_loaded = reopened.get(active.id)
    queued_loaded = reopened.get(queued.id)
    assert active_loaded is not None
    assert active_loaded.status is TaskStatus.RUNNING
    assert active_loaded.session_id == session_id
    assert queued_loaded is not None
    assert queued_loaded.status is TaskStatus.QUEUED
    reopened.close()


async def test_recovery_requeues_queued_tasks_fifo_and_preserves_terminal(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    terminal = Task.create(
        task_id="task-terminal",
        project_id="blender",
        requester_telegram_id=101,
        prompt="already done",
        now=BASE_TIME,
    )
    task_transition_to(terminal, TaskStatus.SUCCEEDED, session_id="ses_old")
    queued_first = Task.create(
        task_id="task-q1",
        project_id="blender",
        requester_telegram_id=101,
        prompt="queued one",
        now=BASE_TIME + timedelta(seconds=1),
    )
    queued_second = Task.create(
        task_id="task-q2",
        project_id="blender",
        requester_telegram_id=101,
        prompt="queued two",
        now=BASE_TIME + timedelta(seconds=2),
    )
    for task in (queued_second, terminal, queued_first):
        store.upsert(task)
    store.close()

    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        assert fake.prompt_calls[0][1] == "queued one"
        fake.complete_success(fake.prompt_calls[0][0], "one done")
        await wait_until(lambda: len(fake.prompt_calls) == 2)
        assert fake.prompt_calls[1][1] == "queued two"
        fake.complete_success(fake.prompt_calls[1][0], "two done")

        first_done = await supervisor.wait_for_task("task-q1", timeout=2.0)
        second_done = await supervisor.wait_for_task("task-q2", timeout=2.0)
        assert first_done.result == "one done"
        assert second_done.result == "two done"
        unchanged = supervisor.get_task("task-terminal")
        assert unchanged is not None
        assert unchanged.status is TaskStatus.SUCCEEDED
        assert unchanged.result == "persisted result"
        assert len(fake.create_session_calls) == 2


async def test_recovery_dispatching_unknown_fails_without_redispatch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    without_session = Task.create(
        task_id="task-disp-no-session",
        project_id="blender",
        requester_telegram_id=101,
        prompt="uncertain dispatch",
        now=BASE_TIME,
    )
    without_session.transition_to(TaskStatus.DISPATCHING)
    with_session = Task.create(
        task_id="task-disp-with-session",
        project_id="blender",
        requester_telegram_id=101,
        prompt="uncertain dispatch with session",
        now=BASE_TIME + timedelta(seconds=1),
    )
    task_transition_to(
        with_session,
        TaskStatus.DISPATCHING,
        session_id="ses_unknown",
    )
    store.upsert(without_session)
    store.upsert(with_session)
    store.close()

    fake = FakeOpenCodeClient()
    fake.sessions["ses_unknown"] = FakeSession(id="ses_unknown", title=None)
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        first = await supervisor.wait_for_task(without_session.id, timeout=2.0)
        second = await supervisor.wait_for_task(with_session.id, timeout=2.0)
        assert first.status is TaskStatus.FAILED
        assert first.error is not None
        assert "Outcome unknown after restart" in first.error
        assert second.status is TaskStatus.FAILED
        assert second.error is not None
        assert "Outcome unknown after restart" in second.error
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []
        assert fake.subscribe_calls == 0
        assert len(fake.get_session_calls) == 1


async def test_recovery_terminal_reconcile_updates_status_and_result(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    task = Task.create(
        task_id="task-recover-terminal",
        project_id="blender",
        requester_telegram_id=101,
        prompt="already running before restart",
        now=BASE_TIME,
    )
    task_transition_to(task, TaskStatus.RUNNING, session_id="ses_live")
    store.upsert(task)
    store.close()

    fake = FakeOpenCodeClient()
    fake.sessions["ses_live"] = FakeSession(
        id="ses_live",
        title="old",
        outcome="succeeded",
        user_prompts=["already running before restart"],
        reply_text="reconciled reply",
        idle_outcome="succeeded",
    )
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        recovered = supervisor.get_task(task.id)
        assert recovered is not None
        assert recovered.status is TaskStatus.SUCCEEDED
        assert recovered.result == "reconciled reply"
        assert recovered.outcome == "succeeded"
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []
        assert fake.subscribe_calls == 0


async def test_recovery_running_reattaches_monitor_and_holds_slot(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    active = Task.create(
        task_id="task-active",
        project_id="blender",
        requester_telegram_id=101,
        prompt="active before restart",
        now=BASE_TIME,
    )
    task_transition_to(active, TaskStatus.RUNNING, session_id="ses_active")
    queued = Task.create(
        task_id="task-queued",
        project_id="blender",
        requester_telegram_id=101,
        prompt="queued after restart",
        now=BASE_TIME + timedelta(seconds=1),
    )
    store.upsert(active)
    store.upsert(queued)
    store.close()

    fake = FakeOpenCodeClient()
    fake.sessions["ses_active"] = FakeSession(id="ses_active", title="active")
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        await wait_until(lambda: fake.subscribe_calls == 1)
        assert supervisor.get_task(active.id).status is TaskStatus.RUNNING
        assert supervisor.get_task(queued.id).status is TaskStatus.QUEUED
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []

        fake.complete_success("ses_active", "resumed reply", include_started=False)
        completed = await supervisor.wait_for_task(active.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "resumed reply"

        await wait_until(lambda: len(fake.prompt_calls) == 1)
        assert fake.prompt_calls[0][1] == "queued after restart"
        fake.complete_success(fake.prompt_calls[0][0], "queued done")
        queued_done = await supervisor.wait_for_task(queued.id, timeout=2.0)
        assert queued_done.status is TaskStatus.SUCCEEDED
        assert len(fake.create_session_calls) == 1


async def test_recovery_unreachable_retries_without_redispatch(tmp_path: Path) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    task = Task.create(
        task_id="task-unreachable",
        project_id="blender",
        requester_telegram_id=101,
        prompt="previously running",
        now=BASE_TIME,
    )
    task_transition_to(task, TaskStatus.RUNNING, session_id="ses_unreach")
    store.upsert(task)
    store.close()

    fake = FakeOpenCodeClient()
    fake.sessions["ses_unreach"] = FakeSession(id="ses_unreach", title=None)
    fake.get_session_always_error = OpenCodeConnectionError("GET /api/session/ses_unreach")
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        await wait_until(lambda: len(fake.get_session_calls) >= 2)
        assert supervisor.get_task(task.id).status is TaskStatus.RUNNING
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []

        fake.get_session_always_error = None
        session = fake.sessions["ses_unreach"]
        session.outcome = "succeeded"
        session.reply_text = "recovered when reachable"
        session.idle_outcome = "succeeded"
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "recovered when reachable"
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []


async def test_recovery_interrupting_attempts_interrupt_and_reconciles(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tasks.db"
    store = make_store(str(db_path))
    task = Task.create(
        task_id="task-interrupting",
        project_id="blender",
        requester_telegram_id=101,
        prompt="interrupted before restart",
        now=BASE_TIME,
    )
    task_transition_to(task, TaskStatus.INTERRUPTING, session_id="ses_interrupting")
    store.upsert(task)
    store.close()

    fake = FakeOpenCodeClient()
    fake.sessions["ses_interrupting"] = FakeSession(
        id="ses_interrupting",
        title=None,
    )
    # auto_complete_interrupt sets the session outcome to interrupted.
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    async with supervisor:
        recovered = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert recovered.status is TaskStatus.INTERRUPTED
        assert recovered.outcome == "interrupted"
        assert fake.interrupt_calls == ["ses_interrupting"]
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []


async def test_shutdown_during_reconcile_retry_is_clean(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    db_path = tmp_path / "tasks.db"
    supervisor, _store = make_supervisor(tmp_path, fake=fake, store_path=db_path)

    await supervisor.start()
    active = await supervisor.submit_task("blender", 101, "retry then shutdown")
    queued = await supervisor.submit_task("blender", 101, "still queued")
    await wait_until(lambda: len(fake.prompt_calls) == 1)
    session_id = fake.prompt_calls[0][0]
    fake.emit_event(session_id, "session.execution.started")
    await wait_until(lambda: supervisor.get_task(active.id).status is TaskStatus.RUNNING)
    fake.get_session_always_error = OpenCodeConnectionError("GET /api/session/ses_fake_1")
    fake.disconnect_streams()
    await wait_until(lambda: len(fake.get_session_calls) >= 2)
    assert supervisor.get_task(active.id).status is TaskStatus.RUNNING
    assert supervisor.get_task(queued.id).status is TaskStatus.QUEUED

    await supervisor.shutdown()
    await asyncio.sleep(0)

    assert fake.closed_streams >= 1
    reopened = TaskStore(str(db_path))
    reopened.initialize()
    loaded_active = reopened.get(active.id)
    loaded_queued = reopened.get(queued.id)
    assert loaded_active is not None
    assert loaded_active.status is TaskStatus.RUNNING
    assert loaded_queued is not None
    assert loaded_queued.status is TaskStatus.QUEUED
    reopened.close()
