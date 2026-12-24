from __future__ import annotations

from pathlib import Path
from typing import Any

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import CommandService
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import OpenCodeConnectionError
from telegram_supervisor.opencode_models import SessionInfo
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.session_state import (
    SessionActivityState,
    resolve_session_activity,
)
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_formatting import validate_telegram_html
from tests.support import (
    FakeOpenCodeClient,
    FakeSession,
    make_project,
    wait_until,
)


def make_session(
    session_id: str = "ses_1",
    *,
    outcome: str | None = None,
    time: dict[str, Any] | None = None,
    title: str = "Session",
) -> SessionInfo:
    payload: dict[str, Any] = {
        "id": session_id,
        "projectID": "project_1",
        "cost": 0.0,
        "tokens": {
            "input": 0.0,
            "output": 0.0,
            "reasoning": 0.0,
            "cache": {"read": 0.0, "write": 0.0},
        },
        "time": time if time is not None else {"created": 100.0, "updated": 200.0},
        "location": {"directory": "/workspace"},
        "title": title,
    }
    if outcome is not None:
        payload["outcome"] = outcome
    return SessionInfo.model_validate(payload)


def test_activity_resolution_uses_active_endpoint_and_outcome_separately() -> None:
    session = make_session()

    running = resolve_session_activity(
        session,
        active_sessions={"ses_1": "running"},
    )
    assert running.state is SessionActivityState.RUNNING
    assert running.active_status == "running"
    assert running.active_query_available is True
    assert running.is_running is True
    assert running.last_outcome is None

    # An active session is running even if stale terminal metadata exists.
    stale_terminal = make_session(outcome="succeeded")
    assert (
        resolve_session_activity(
            stale_terminal,
            active_sessions={"ses_1": "running"},
        ).state
        is SessionActivityState.RUNNING
    )

    completed = resolve_session_activity(
        make_session(outcome="succeeded"),
        active_sessions={},
    )
    assert completed.state is SessionActivityState.COMPLETED
    assert completed.last_outcome == "succeeded"
    assert completed.is_terminal is True

    failed = resolve_session_activity(
        make_session(outcome="failed"),
        active_sessions={},
    )
    assert failed.state is SessionActivityState.FAILED

    interrupted = resolve_session_activity(
        make_session(outcome="interrupted"),
        active_sessions={},
    )
    assert interrupted.state is SessionActivityState.INTERRUPTED

    idle = resolve_session_activity(session, active_sessions={})
    assert idle.state is SessionActivityState.IDLE
    assert idle.last_outcome is None
    assert idle.is_terminal is False

    unknown_outcome = resolve_session_activity(
        make_session(outcome="mystery"),
        active_sessions={},
    )
    assert unknown_outcome.state is SessionActivityState.UNKNOWN
    assert unknown_outcome.last_outcome == "mystery"
    assert unknown_outcome.is_terminal is False

    unknown_active = resolve_session_activity(
        make_session(outcome="succeeded"),
        active_sessions=None,
        active_query_error="ConnectionError: active lookup failed",
    )
    assert unknown_active.state is SessionActivityState.UNKNOWN
    assert unknown_active.last_outcome == "succeeded"
    assert unknown_active.active_query_available is False
    assert "could not be retrieved" in (unknown_active.detail or "")
    assert "ConnectionError" not in (unknown_active.detail or "")


def test_activity_resolution_handles_missing_timestamps_without_inferring_state() -> None:
    no_time = SessionInfo.model_validate(
        {
            "id": "ses_old",
            "projectID": "project_1",
            "cost": 0.0,
            "tokens": {
                "input": 0.0,
                "output": 0.0,
                "reasoning": 0.0,
                "cache": {"read": 0.0, "write": 0.0},
            },
            "location": {"directory": "/workspace"},
        }
    )
    assert no_time.time.created is None
    assert no_time.time.updated is None
    activity = resolve_session_activity(no_time, active_sessions={})
    assert activity.state is SessionActivityState.IDLE

    old_timestamp = make_session(
        time={"created": 1.0, "updated": 2.0},
        outcome=None,
    )
    assert (
        resolve_session_activity(old_timestamp, active_sessions={}).state
        is SessionActivityState.IDLE
    )
    assert (
        resolve_session_activity(
            old_timestamp,
            active_sessions={"ses_1": "running"},
        ).state
        is SessionActivityState.RUNNING
    )


def make_supervisor(
    tmp_path: Path,
    fakes: dict[str, FakeOpenCodeClient],
    *,
    pre_tasks: list[Task] | None = None,
) -> tuple[Supervisor, TaskStore]:
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    for task in pre_tasks or []:
        store.upsert(task)
    supervisor = Supervisor(
        [make_project(project_id) for project_id in fakes],
        store,
        client_factory=lambda project: fakes[project.id],
        reconnect_delay=0.01,
    )
    return supervisor, store


def make_service(supervisor: object, allowed: list[int] | None = None) -> CommandService:
    return CommandService(
        supervisor,  # type: ignore[arg-type]
        TelegramAuthorization(allowed or [101]),
    )


def assistant_text_message(text: str) -> dict[str, Any]:
    return {
        "id": "msg_assistant",
        "time": {"created": 50.0},
        "type": "assistant",
        "agent": "build",
        "model": {"id": "model", "providerID": "provider"},
        "content": [{"type": "text", "text": text}],
    }


async def test_sessions_and_session_commands_show_distinct_activity_states(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.sessions["ses_running"] = FakeSession(
        id="ses_running",
        title="Blender scene generation",
        outcome=None,
        active=True,
        updated_at=500.0,
        messages=[{"id": "msg_user", "time": {"created": 30.0}, "type": "user", "text": "Start"}],
    )
    blender.sessions["ses_idle"] = FakeSession(
        id="ses_idle",
        title="Configure Blender MCP",
        outcome=None,
        active=False,
        updated_at=400.0,
        messages=[{"id": "msg_u", "time": {"created": 20.0}, "type": "user", "text": "Hi"}],
    )
    blender.sessions["ses_completed"] = FakeSession(
        id="ses_completed",
        title="Completed scene",
        outcome="succeeded",
        active=False,
        updated_at=300.0,
        messages=[assistant_text_message("Completed work")],
    )
    blender.sessions["ses_failed"] = FakeSession(
        id="ses_failed",
        title="Failed scene",
        outcome="failed",
        active=False,
        updated_at=200.0,
    )
    blender.sessions["ses_interrupted"] = FakeSession(
        id="ses_interrupted",
        title="Interrupted scene",
        outcome="interrupted",
        active=False,
        updated_at=150.0,
    )
    blender.sessions["ses_unknown"] = FakeSession(
        id="ses_unknown",
        title="Previous experiment",
        outcome="unrecognized",
        active=False,
        updated_at=100.0,
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        listing = await service.handle_message(101, "/sessions blender")
        validate_telegram_html(listing)
        assert "OpenCode Sessions — blender" in listing
        assert "State: RUNNING" in listing
        assert "State: IDLE" in listing
        assert "State: COMPLETED" in listing
        assert "State: FAILED" in listing
        assert "State: INTERRUPTED" in listing
        assert "State: UNKNOWN" in listing
        assert "External / origin unknown" in listing
        assert "User: Start" in listing
        assert "Assistant: Completed work" in listing
        assert "Last activity:" in listing
        assert "Session: ses_running" in listing
        assert "Activity note:" in listing

        running_detail = await service.handle_message(101, "/session blender ses_running")
        validate_telegram_html(running_detail)
        assert "Existence: present" in running_detail
        assert "Execution activity: RUNNING" in running_detail
        assert "Active status: running" in running_detail
        assert "Last recorded outcome: none recorded" in running_detail
        assert "Associated Supervisor task: none" in running_detail
        assert "Latest message:" in running_detail
        assert "Origin: External / origin unknown" in running_detail

        completed_detail = await service.handle_message(101, "/session blender ses_completed")
        validate_telegram_html(completed_detail)
        assert "Execution activity: COMPLETED" in completed_detail
        assert "Last recorded outcome: succeeded" in completed_detail
        assert "Summary" in completed_detail
        assert "Completed work" in completed_detail

        unknown_detail = await service.handle_message(101, "/session blender ses_unknown")
        validate_telegram_html(unknown_detail)
        assert "Execution activity: UNKNOWN" in unknown_detail
        assert "Activity note:" in unknown_detail
        assert "Last recorded outcome: unrecognized" in unknown_detail


async def test_unknown_activity_when_active_endpoint_fails(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.sessions["ses_done"] = FakeSession(
        id="ses_done",
        title="Done session",
        outcome="succeeded",
        active=False,
        updated_at=200.0,
    )
    blender.active_sessions_always_error = OpenCodeConnectionError(
        "GET /api/session/active",
        project_id="blender",
        base_url="http://opencode.test",
        method="GET",
        path="/api/session/active",
        category="connection refused",
        cause_message="connection refused",
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        listing = await service.handle_message(101, "/sessions blender")
        validate_telegram_html(listing)
        assert "State: UNKNOWN" in listing
        assert "Last recorded outcome: succeeded" in listing
        assert "Activity note:" in listing
        assert "active_sessions" not in listing
        assert "ConnectionError" not in listing

        detail = await service.handle_message(101, "/session blender ses_done")
        validate_telegram_html(detail)
        assert "Execution activity: UNKNOWN" in detail
        assert "Last recorded outcome: succeeded" in detail


async def test_sessions_display_unknown_timestamps_and_tui_sessions_isolated_by_project(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    blender.sessions["ses_tui"] = FakeSession(
        id="ses_tui",
        title="TUI session",
        outcome=None,
        active=True,
        created_at=None,  # type: ignore[arg-type]
        updated_at=None,  # type: ignore[arg-type]
    )
    dotnet.sessions["ses_dotnet"] = FakeSession(
        id="ses_dotnet",
        title="Dotnet idle",
        outcome=None,
        active=False,
        updated_at=None,  # type: ignore[arg-type]
    )
    supervisor, _store = make_supervisor(
        tmp_path,
        {"blender": blender, "dotnet": dotnet},
    )
    service = make_service(supervisor)

    async with supervisor:
        blender_listing = await service.handle_message(101, "/sessions blender")
        validate_telegram_html(blender_listing)
        assert "Created: unknown" in blender_listing
        assert "Last activity: unknown" in blender_listing
        assert "State: RUNNING" in blender_listing
        assert "Associated" not in blender_listing
        assert "ses_dotnet" not in blender_listing

        dotnet_listing = await service.handle_message(101, "/sessions dotnet")
        validate_telegram_html(dotnet_listing)
        assert "State: IDLE" in dotnet_listing
        assert "ses_dotnet" in dotnet_listing
        assert "ses_tui" not in dotnet_listing


async def test_running_task_with_active_session_is_not_finalized_by_reconcile(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, {"blender": fake})

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "long work")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        fake.emit_event(session_id, "session.execution.started", {"sessionID": session_id})
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)

        # Even if historical idle/text messages are present, an active session
        # must not be finalized during reconciliation.
        fake.sessions[session_id].messages = [
            assistant_text_message("Historical assistant output"),
            {
                "id": "msg_old_idle",
                "time": {"created": 1.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake.sessions[session_id].active = True
        fake.sessions[session_id].outcome = None
        fake.disconnect_streams()
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        await wait_until(lambda: len(fake.get_messages_calls) >= 1)
        await wait_until(lambda: fake.subscribe_calls >= 2)
        assert supervisor.get_task(task.id).status is TaskStatus.RUNNING

        fake.sessions[session_id].messages = [
            assistant_text_message("finished later"),
            {
                "id": "msg_final_idle",
                "time": {"created": 60.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake.complete_success(session_id, "finished later", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "finished later"


async def test_delayed_execution_event_and_missing_event_reconcile(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient()
    supervisor, _store = make_supervisor(tmp_path, {"blender": fake})

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "delayed event task")
        await wait_until(lambda: len(fake.prompt_calls) == 1)
        session_id = fake.prompt_calls[0][0]
        assert supervisor.get_task(task.id).status is TaskStatus.DISPATCHING
        assert fake.sessions[session_id].active is True

        fake.emit_event(session_id, "session.execution.started", {"sessionID": session_id})
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)

        # Missing terminal event: reconcile through session outcome after disconnect.
        fake.sessions[session_id].outcome = "succeeded"
        fake.sessions[session_id].active = False
        fake.disconnect_streams()
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "Mock reply: delayed event task" or completed.result is None


async def test_recovery_dispatching_active_session_resumes_monitoring(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    fake.sessions["ses_active"] = FakeSession(
        id="ses_active",
        title="Supervisor task task-active",
        outcome=None,
        active=True,
    )
    task = Task.create(
        task_id="task-active",
        project_id="blender",
        requester_telegram_id=101,
        prompt="active before restart",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_active")
    supervisor, _store = make_supervisor(
        tmp_path,
        {"blender": fake},
        pre_tasks=[task],
    )

    async with supervisor:
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []
        await wait_until(lambda: fake.subscribe_calls == 1)
        fake.complete_success("ses_active", "recovered active task", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "recovered active task"


async def test_recovery_with_unknown_session_state_waits_without_failing(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    fake.sessions["ses_unknown"] = FakeSession(
        id="ses_unknown",
        title="Supervisor task task-unknown",
        outcome=None,
        active=True,
    )
    fake.active_sessions_always_error = OpenCodeConnectionError(
        "GET /api/session/active",
        project_id="blender",
        base_url="http://opencode.test",
        method="GET",
        path="/api/session/active",
        category="connection refused",
        cause_message="connection refused",
    )
    task = Task.create(
        task_id="task-unknown",
        project_id="blender",
        requester_telegram_id=101,
        prompt="unknown state",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_unknown")
    supervisor, _store = make_supervisor(
        tmp_path,
        {"blender": fake},
        pre_tasks=[task],
    )

    async with supervisor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 2)
        recovered = supervisor.get_task(task.id)
        assert recovered is not None
        assert recovered.status is TaskStatus.DISPATCHING
        assert recovered.failure_stage is None
        assert fake.create_session_calls == []
        assert fake.prompt_calls == []

        fake.active_sessions_always_error = None
        await wait_until(lambda: supervisor.get_task(task.id).status is TaskStatus.RUNNING)
        await wait_until(lambda: fake.subscribe_calls == 1)
        fake.complete_success("ses_unknown", "resumed after state known", include_started=False)
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "resumed after state known"
