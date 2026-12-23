from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import CommandService, format_task_notification
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeProtocolError,
)
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.supervisor import Supervisor, UnknownProjectError
from telegram_supervisor.telegram_formatting import split_telegram_messages
from tests.support import (
    FakeOpenCodeClient,
    FakeSession,
    make_project,
    wait_until,
)

BASE_TIME = datetime(2026, 12, 23, 20, 15, tzinfo=UTC)
UPDATED_NEW = datetime(2026, 12, 23, 20, 15, tzinfo=UTC).timestamp()
UPDATED_OLD = datetime(2026, 12, 23, 19, 42, tzinfo=UTC).timestamp()


def assistant_message(
    message_id: str,
    *,
    created: float,
    text: str | None = None,
    content_extra: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = list(content_extra or [])
    if text is not None:
        content.append({"type": "text", "text": text})
    return {
        "id": message_id,
        "time": {"created": created},
        "type": "assistant",
        "agent": "build",
        "model": {"id": "model", "providerID": "provider"},
        "content": content,
    }


def user_message(message_id: str, *, created: float, text: str) -> dict[str, Any]:
    return {
        "id": message_id,
        "time": {"created": created},
        "type": "user",
        "text": text,
    }


def idle_message(message_id: str, *, created: float, outcome: str = "succeeded") -> dict[str, Any]:
    return {
        "id": message_id,
        "time": {"created": created},
        "type": "idle",
        "outcome": outcome,
    }


def make_supervisor_with_fakes(
    tmp_path: Path,
    fakes: dict[str, FakeOpenCodeClient],
    *,
    pre_tasks: list[Task] | None = None,
) -> tuple[Supervisor, TaskStore]:
    projects = [make_project(project_id) for project_id in fakes]
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    for task in pre_tasks or []:
        store.upsert(task)
    supervisor = Supervisor(
        projects,
        store,
        client_factory=lambda project: fakes[project.id],
        reconnect_delay=0.01,
    )
    return supervisor, store


def make_service(supervisor: Supervisor, allowed: list[int] | None = None) -> CommandService:
    return CommandService(supervisor, TelegramAuthorization(allowed or [101, 202]))


async def test_supervisor_routes_session_operations_to_correct_profile(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    blender.sessions["ses_blender"] = FakeSession(
        id="ses_blender",
        title="Blender scene",
        outcome="succeeded",
        updated_at=200.0,
    )
    dotnet.sessions["ses_dotnet"] = FakeSession(id="ses_dotnet", title="Dotnet app")
    supervisor, _store = make_supervisor_with_fakes(
        tmp_path,
        {"blender": blender, "dotnet": dotnet},
    )

    async with supervisor:
        blender_sessions = await supervisor.list_sessions("blender", limit=5)
        dotnet_sessions = await supervisor.list_sessions("dotnet", limit=5)
        fetched = await supervisor.get_session("blender", "ses_blender")
        messages = await supervisor.get_messages("blender", "ses_blender", limit=2, order="desc")

        assert [session.id for session in blender_sessions.data] == ["ses_blender"]
        assert [session.id for session in dotnet_sessions.data] == ["ses_dotnet"]
        assert fetched.title == "Blender scene"
        assert messages.data == []
        assert blender.list_sessions_calls[0]["limit"] == 5
        assert dotnet.list_sessions_calls[0]["limit"] == 5
        assert blender.get_session_calls == ["ses_blender"]
        assert dotnet.get_session_calls == []
        assert blender.get_messages_queries[0]["limit"] == 2
        assert blender.get_messages_queries[0]["order"] == "desc"

        blender.list_sessions_always_error = OpenCodeConnectionError("GET /api/session")
        with pytest.raises(OpenCodeConnectionError):
            await supervisor.list_sessions("blender")
        unaffected = await supervisor.list_sessions("dotnet")
        assert [session.id for session in unaffected.data] == ["ses_dotnet"]

        with pytest.raises(UnknownProjectError):
            await supervisor.list_sessions("missing")


async def test_start_help_and_projects_commands(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    dotnet.server_info_always_error = OpenCodeConnectionError("GET /api/info")
    supervisor, _store = make_supervisor_with_fakes(
        tmp_path,
        {"blender": blender, "dotnet": dotnet},
    )
    service = make_service(supervisor)

    async with supervisor:
        start = await service.handle_message(101, "/start")
        help_text = await service.handle_message(101, "/help")
        projects = await service.handle_message(101, "/projects")

        assert "Welcome to the OpenCode Supervisor" in start
        assert "/projects" in start and "/task" in start and "/sessions" in start
        assert "Projects" in help_text
        assert "Task management" in help_text
        assert "Session inspection" in help_text
        assert "/history" in help_text

        assert "blender" in projects
        assert "reachable" in projects
        assert "2.6.7" in projects
        assert "dotnet" in projects
        assert "unreachable" in projects
        assert "Active task: none" in projects
        assert "Queued tasks: 0" in projects
        assert "healthy" not in projects.lower()


async def test_projects_command_shows_active_and_queued_tasks(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        first = await supervisor.submit_task("blender", 101, "first")
        second = await supervisor.submit_task("blender", 101, "second")
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        session_id = blender.prompt_calls[0][0]
        blender.emit_event(session_id, "session.execution.started")
        await wait_until(lambda: supervisor.get_task(first.id).status is TaskStatus.RUNNING)

        reply = await service.handle_message(101, "/projects")
        assert first.id in reply
        assert "RUNNING" in reply
        assert "Queued tasks: 1" in reply
        # Keep references used for clarity.
        assert supervisor.get_task(second.id).status is TaskStatus.QUEUED


async def test_sessions_session_and_history_commands_with_numbered_selection(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    blender.sessions["ses_old"] = FakeSession(
        id="ses_old",
        title="Older external session",
        updated_at=UPDATED_OLD,
        messages=[
            user_message("msg_1", created=10.0, text="old prompt"),
            assistant_message("msg_2", created=11.0, text="old reply"),
        ],
    )
    blender.sessions["ses_new"] = FakeSession(
        id="ses_new",
        title="Configure Blender MCP",
        outcome="succeeded",
        updated_at=UPDATED_NEW,
        messages=[
            user_message("msg_1", created=10.0, text="first request"),
            assistant_message(
                "msg_2",
                created=11.0,
                content_extra=[
                    {
                        "type": "tool",
                        "id": "call_1",
                        "name": "edit",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "src/mcp.py"},
                            "content": [{"type": "text", "text": "edited"}],
                        },
                        "time": {"created": 11.0},
                    }
                ],
            ),
            user_message("msg_3", created=12.0, text="latest request"),
            assistant_message("msg_4", created=13.0, text="latest response <ok> & done"),
            idle_message("msg_5", created=14.0),
        ],
    )
    dotnet.sessions["ses_dotnet"] = FakeSession(
        id="ses_dotnet",
        title="Dotnet external",
        updated_at=300.0,
    )
    supervisor, _store = make_supervisor_with_fakes(
        tmp_path,
        {"blender": blender, "dotnet": dotnet},
    )
    service = make_service(supervisor)

    async with supervisor:
        listing = await service.handle_message(101, "/sessions blender")
        assert "Recent sessions for blender:" in listing
        assert "1. Configure Blender MCP" in listing
        assert "2. Older external session" in listing
        assert "Session: ses_new" in listing
        assert "External/OpenCode session" in listing
        assert "23/12/2026 20:15 UTC" in listing
        assert "23/12/2026 19:42 UTC" in listing
        assert blender.list_sessions_calls[-1]["limit"] == 10
        assert blender.list_sessions_calls[-1]["order"] == "desc"

        session_reply = await service.handle_message(101, "/session blender 1")
        assert "Session: ses_new" in session_reply
        assert "Title: Configure Blender MCP" in session_reply
        assert "Project: blender" in session_reply
        assert "Summary" in session_reply
        assert "latest response" in session_reply
        assert "Files created or modified" in session_reply
        assert "src/mcp.py" in session_reply

        history = await service.handle_message(101, "/history blender 1 3")
        assert "History for blender / ses_new" in history
        assert "Showing the latest 3 message(s)" in history
        assert "Older messages may be omitted" in history
        # Newest three are returned in chronological order.
        assert history.index("latest request") < history.index("latest response")
        assert "Idle: Succeeded" in history
        assert "first request" not in history
        assert "Tool: edit" not in history
        assert "&lt;ok&gt; &amp; done" in history

        full_history = await service.handle_message(101, "/history blender ses_new 5")
        assert "Tool: edit" in full_history
        assert "filePath=src/mcp.py" in full_history
        assert "{" not in full_history

        # Numbered selection is scoped to the authorized user and project.
        other_user = await service.handle_message(202, "/history blender 1")
        assert "Session number 1 is not available" in other_user
        other_project = await service.handle_message(101, "/session dotnet 1")
        assert "Session number 1 is not available" in other_project

        # Project routing: dotnet sessions are resolved from dotnet's client.
        dotnet_reply = await service.handle_message(101, "/sessions dotnet")
        assert "Dotnet external" in dotnet_reply
        assert dotnet.list_sessions_calls
        assert dotnet.get_session_calls == []


async def test_empty_invalid_and_unauthorized_session_commands(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        assert await service.handle_message(101, "/sessions blender") == (
            "No sessions found for blender."
        )
        blender.sessions["ses_empty"] = FakeSession(
            id="ses_empty",
            title="Empty",
            messages=[],
        )
        assert "No messages found for session ses_empty" in await service.handle_message(
            101, "/history blender ses_empty"
        )
        assert "Session not found" in await service.handle_message(
            101, "/session blender ses_missing"
        )
        assert "Session not found" in await service.handle_message(
            101, "/history blender ses_missing"
        )
        assert "Invalid session ID" in await service.handle_message(
            101, "/session blender not-a-session"
        )
        assert "Limit must be between" in await service.handle_message(101, "/sessions blender 0")
        assert "Limit must be a positive integer" in await service.handle_message(
            101, "/history blender ses_empty nope"
        )
        assert "Usage: /sessions" in await service.handle_message(101, "/sessions")
        assert "Usage: /session" in await service.handle_message(101, "/session blender")
        assert "Usage: /history" in await service.handle_message(101, "/history blender")

        calls_before = (
            len(blender.list_sessions_calls),
            len(blender.get_session_calls),
            len(blender.get_messages_calls),
        )
        for command in (
            "/start",
            "/help",
            "/projects",
            "/status",
            "/sessions blender",
            "/session blender ses_empty",
            "/history blender ses_empty",
        ):
            reply = await service.handle_message(999, command)
            assert reply.startswith("Unauthorized")
        assert calls_before == (
            len(blender.list_sessions_calls),
            len(blender.get_session_calls),
            len(blender.get_messages_calls),
        )


async def test_status_command_recent_tasks_and_user_scoping(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    own_task = Task.create(
        task_id="task-own",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Own task prompt",
        now=BASE_TIME,
    )
    own_task.transition_to(TaskStatus.DISPATCHING, at=BASE_TIME)
    own_task.attach_session("ses_own", at=BASE_TIME)
    own_task.transition_to(TaskStatus.RUNNING, at=BASE_TIME)
    own_task.transition_to(
        TaskStatus.SUCCEEDED,
        at=BASE_TIME,
        outcome="succeeded",
        result="Finished own task",
        completion_report="Files created or modified:\n- src/app.py",
    )
    other_task = Task.create(
        task_id="task-other",
        project_id="blender",
        requester_telegram_id=202,
        prompt="Other user's task",
        now=BASE_TIME,
    )
    supervisor, _store = make_supervisor_with_fakes(
        tmp_path,
        {"blender": blender},
        pre_tasks=[own_task, other_task],
    )
    service = make_service(supervisor)

    async with supervisor:
        recent = await service.handle_message(101, "/status")
        assert "task-own" in recent
        assert "Own task prompt" in recent
        assert "task-other" not in recent
        assert "Other user's task" not in recent

        detail = await service.handle_message(101, "/status task-own")
        assert "Task: task-own" in detail
        assert "Prompt: Own task prompt" in detail
        assert "Submitted:" in detail
        assert "Completed:" in detail
        assert "Session: ses_own" in detail
        assert "Result:" in detail
        assert "Finished own task" in detail
        assert "src/app.py" in detail
        assert "Completed: 23/12/2026" in detail

        hidden = await service.handle_message(101, "/status task-other")
        assert hidden == "Task not found: task-other"

        no_tasks = await service.handle_message(555, "/status")
        assert no_tasks.startswith("Unauthorized")
        service_allowed = make_service(supervisor, [999])
        empty = await service_allowed.handle_message(999, "/status")
        assert empty == "No tasks found for your account."


async def test_cancel_cannot_target_another_users_task(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    other_task = Task.create(
        task_id="task-other",
        project_id="blender",
        requester_telegram_id=202,
        prompt="Other user's work",
        now=BASE_TIME,
    )
    supervisor, _store = make_supervisor_with_fakes(
        tmp_path,
        {"blender": blender},
        pre_tasks=[other_task],
    )
    service = make_service(supervisor)

    async with supervisor:
        reply = await service.handle_message(101, "/cancel task-other")
        assert reply == "Task not found: task-other"
        reloaded = supervisor.get_task("task-other")
        assert reloaded is not None
        assert reloaded.requester_telegram_id == 202
        assert reloaded.status is not TaskStatus.CANCELLED


async def test_successful_completion_stores_summary_files_commands_and_warnings(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})
    notifications: list[Task] = []

    async def on_change(task: Task) -> None:
        if task.is_terminal:
            notifications.append(task)

    supervisor.set_task_change_callback(on_change)

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "Add feature and test it")
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        session_id = blender.prompt_calls[0][0]
        session = blender.sessions[session_id]
        session.messages = [
            user_message("msg_1", created=1.0, text="Add feature and test it"),
            assistant_message(
                "msg_2",
                created=2.0,
                content_extra=[
                    {
                        "type": "reasoning",
                        "text": "Plan the implementation.",
                    },
                    {
                        "type": "tool",
                        "id": "call_edit",
                        "name": "edit",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "src/feature.py"},
                            "content": [{"type": "text", "text": "updated"}],
                        },
                        "time": {"created": 2.0},
                    },
                    {
                        "type": "tool",
                        "id": "call_test",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest -q"},
                            "content": [{"type": "text", "text": "4 passed"}],
                        },
                        "time": {"created": 3.0},
                    },
                    {"type": "text", "text": "Implemented the feature and verified tests."},
                ],
            ),
            idle_message("msg_idle", created=4.0),
        ]
        session.outcome = "succeeded"
        blender.emit_event(session_id, "session.execution.succeeded", {"sessionID": session_id})

        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result == "Implemented the feature and verified tests."
        assert completed.completion_report is not None
        assert "Files created or modified:" in completed.completion_report
        assert "- src/feature.py" in completed.completion_report
        assert "Commands and tests:" in completed.completion_report
        assert "bash: pytest -q [completed]" in completed.completion_report
        assert "4 passed" in completed.completion_report

        notification = format_task_notification(completed)
        assert "blender" in notification
        assert "Add feature and test it" in notification
        assert "Implemented the feature" in notification
        assert "src/feature.py" in notification
        assert "pytest -q" in notification
        assert "4 passed" in notification
        assert session_id in notification
        assert task.id in notification
        assert notifications and notifications[-1].id == task.id


async def test_message_retrieval_failure_does_not_fail_completed_task(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.get_messages_always_error = OpenCodeProtocolError(
        "Malformed session messages response: data.0.content.0.type"
    )
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "Complete but unreadable")
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        session_id = blender.prompt_calls[0][0]
        with caplog.at_level(logging.WARNING):
            blender.complete_success(session_id, "reply that cannot be fetched")

        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.outcome == "succeeded"
        assert completed.result is None
        assert completed.completion_report is not None
        assert "Summary incomplete" in completed.completion_report
        assert "could not be retrieved" in completed.completion_report
        assert "Malformed session messages" not in format_task_notification(completed)
        assert "Could not retrieve messages" in caplog.text
        assert "Malformed session messages response" in caplog.text


async def test_completion_without_final_response_uses_best_available_history(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "Partial work")
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        session_id = blender.prompt_calls[0][0]
        session = blender.sessions[session_id]
        session.messages = [
            assistant_message(
                "msg_1",
                created=1.0,
                content_extra=[
                    {"type": "reasoning", "text": "I edited the file but stopped early."},
                    {
                        "type": "tool",
                        "id": "call_1",
                        "name": "write",
                        "state": {
                            "status": "completed",
                            "input": {"path": "src/partial.py"},
                            "content": [{"type": "text", "text": "written"}],
                        },
                        "time": {"created": 1.0},
                    },
                ],
            ),
            idle_message("msg_2", created=2.0),
        ]
        session.outcome = "succeeded"
        blender.emit_event(session_id, "session.execution.succeeded", {"sessionID": session_id})

        completed = await supervisor.wait_for_task(task.id, timeout=2.0)
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.result is None
        assert completed.completion_report is not None
        assert "Summary incomplete" in completed.completion_report
        assert "Best available assistant context" in completed.completion_report
        assert "src/partial.py" in completed.completion_report
        notification = format_task_notification(completed)
        assert "Summary unavailable" in notification
        assert "Best available assistant context" in notification
        assert "src/partial.py" in notification


async def test_long_completion_notification_splits_and_escapes(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    supervisor, _store = make_supervisor_with_fakes(tmp_path, {"blender": blender})

    async with supervisor:
        task = await supervisor.submit_task("blender", 101, "Long output")
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        session_id = blender.prompt_calls[0][0]
        long_reply = ("Agent output with <tag> & special chars. " * 400).strip()
        blender.sessions[session_id].messages = [
            assistant_message("msg_1", created=1.0, text=long_reply),
            idle_message("msg_2", created=2.0),
        ]
        blender.sessions[session_id].outcome = "succeeded"
        blender.emit_event(session_id, "session.execution.succeeded", {"sessionID": session_id})
        completed = await supervisor.wait_for_task(task.id, timeout=2.0)

    notification = format_task_notification(completed)
    assert "<tag>" not in notification
    assert "&lt;tag&gt; &amp; special chars" in notification
    chunks = split_telegram_messages(notification, max_length=4096)
    assert len(chunks) > 1
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert any("Agent output with &lt;tag&gt;" in chunk for chunk in chunks)
