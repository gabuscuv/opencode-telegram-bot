from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from telegram_supervisor.commands import format_session_event_notification
from telegram_supervisor.notification_state import NotificationStateStore
from telegram_supervisor.opencode_errors import OpenCodeConnectionError, OpenCodeProtocolError
from telegram_supervisor.session_monitor import (
    SessionEventKind,
    SessionEventMonitor,
    SessionEventNotification,
    SessionOrigin,
)
from telegram_supervisor.telegram_formatting import validate_telegram_html
from tests.support import (
    FakeOpenCodeClient,
    FakeSession,
    make_event,
    make_project,
    wait_until,
)


async def wait_for_notifications(
    notifications: list[SessionEventNotification],
    count: int,
    *,
    timeout: float = 3.0,
) -> None:
    await wait_until(lambda: len(notifications) >= count, timeout=timeout)


def make_monitor(
    tmp_path: Path,
    fakes: dict[str, FakeOpenCodeClient],
    notifications: list[SessionEventNotification] | None = None,
    *,
    state_path: Path | None = None,
    task_lookup: Any = None,
    callback: Any = None,
    initial_backoff: float = 0.01,
    max_backoff: float = 0.05,
    include_completion_summary: bool = False,
    summary_max_chars: int = 500,
) -> SessionEventMonitor:
    if callback is None:

        async def on_notification(notification: SessionEventNotification) -> None:
            if notifications is not None:
                notifications.append(notification)

        callback = on_notification
    store = NotificationStateStore(state_path or (tmp_path / "notifications.db"))
    return SessionEventMonitor(
        [make_project(project_id) for project_id in fakes],
        state_store=store,
        client_factory=lambda project: fakes[project.id],
        on_notification=callback,
        task_lookup=task_lookup,
        initial_backoff=initial_backoff,
        max_backoff=max_backoff,
        backoff_jitter=0.0,
        stable_connection_seconds=60.0,
        include_completion_summary=include_completion_summary,
        summary_max_chars=summary_max_chars,
    )


async def test_tui_created_session_notification_contains_context(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event(
            "ses_tui",
            "session.created",
            {"title": "Kamiya Nao - Knight", "projectID": "internal"},
        )
        await wait_for_notifications(notifications, 1)

    notification = notifications[0]
    assert notification.kind is SessionEventKind.SESSION_CREATED
    assert notification.project_id == "blender"
    assert notification.session_id == "ses_tui"
    assert notification.session_title == "Kamiya Nao - Knight"
    assert notification.origin is SessionOrigin.EXTERNAL_UNKNOWN
    assert notification.timestamp is not None

    formatted = format_session_event_notification(notification)
    validate_telegram_html(formatted)
    assert "OpenCode session created" in formatted
    assert "Project: blender" in formatted
    assert "Session: Kamiya Nao - Knight" in formatted
    assert "Session ID: ses_tui" in formatted
    assert "Origin: External / origin unknown" in formatted
    assert "Created:" in formatted
    assert "execution started" not in formatted.lower()


async def test_execution_started_in_existing_session_and_multiple_executions(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_existing"] = FakeSession(
        id="ses_existing",
        title="Previously created session",
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        assert notifications == []

        fake.emit_event("ses_existing", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        assert notifications[0].kind is SessionEventKind.EXECUTION_STARTED
        assert notifications[0].session_title == "Previously created session"
        assert notifications[0].origin is SessionOrigin.EXTERNAL_UNKNOWN

        fake.emit_event("ses_existing", "session.execution.succeeded")
        await wait_for_notifications(notifications, 2)
        assert notifications[1].kind is SessionEventKind.EXECUTION_SUCCEEDED
        assert notifications[1].outcome == "succeeded"

        fake.emit_event("ses_existing", "session.execution.started")
        await wait_for_notifications(notifications, 3)
        assert notifications[2].kind is SessionEventKind.EXECUTION_STARTED

        fake.emit_event(
            "ses_existing",
            "session.execution.failed",
            {"error": {"type": "provider_error", "message": "boom <x> & y"}},
        )
        await wait_for_notifications(notifications, 4)
        failed = notifications[3]
        assert failed.kind is SessionEventKind.EXECUTION_FAILED
        assert failed.error == "provider_error: boom <x> & y"
        formatted = format_session_event_notification(failed)
        validate_telegram_html(formatted)
        assert "boom &lt;x&gt; &amp; y" in formatted

        fake.emit_event(
            "ses_existing",
            "session.execution.started",
        )
        await wait_for_notifications(notifications, 5)
        fake.emit_event(
            "ses_existing",
            "session.execution.interrupted",
            {"reason": "user"},
        )
        await wait_for_notifications(notifications, 6)
        interrupted = notifications[5]
        assert interrupted.kind is SessionEventKind.EXECUTION_INTERRUPTED
        assert interrupted.reason == "user"
        formatted = format_session_event_notification(interrupted)
        validate_telegram_html(formatted)
        assert "Reason: user" in formatted


async def test_supervisor_managed_sessions_do_not_generate_proactive_notifications(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_task"] = FakeSession(
        id="ses_task",
        title="Supervisor task task-1",
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(
        tmp_path,
        {"blender": fake},
        notifications,
        task_lookup=lambda session_id: (
            SimpleNamespace(id="task-1") if session_id == "ses_task" else None
        ),
    )

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event(
            "ses_task",
            "session.execution.started",
        )
        fake.emit_event("ses_task", "session.execution.succeeded")
        fake.emit_event("ses_task", "session.created", {"title": "Supervisor task task-1"})
        await asyncio.sleep(0.05)
        assert notifications == []

    # Title convention alone (before task record attachment) also suppresses.
    fake2 = FakeOpenCodeClient(name="blender")
    notifications2: list[SessionEventNotification] = []
    monitor2 = make_monitor(tmp_path, {"blender": fake2}, notifications2)
    async with monitor2:
        await wait_until(lambda: fake2.get_active_sessions_calls >= 1)
        fake2.emit_event(
            "ses_title_task",
            "session.created",
            {"title": "Supervisor task task-2"},
        )
        fake2.emit_event("ses_title_task", "session.execution.started")
        await asyncio.sleep(0.05)
        assert notifications2 == []


async def test_monitor_requests_unfiltered_stream_and_ignores_malformed_events(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        assert fake.subscribe_types_calls == [None]

        missing_session_id = make_event(
            "evt_bad_1",
            "session.created",
            {"title": "No session id"},
            session_id="ses_bad",
        )
        bad_title = make_event(
            "evt_bad_2",
            "session.created",
            {"sessionID": "ses_bad", "title": 123},
            session_id="ses_bad",
        )
        bad_failure = make_event(
            "evt_bad_3",
            "session.execution.failed",
            {"sessionID": "ses_bad", "error": "not-an-object"},
            session_id="ses_bad",
        )
        connection_event = make_event("evt_conn", "server.connected", {"stream": "stream_x"})
        with caplog.at_level(logging.WARNING):
            fake.send_event(missing_session_id)
            fake.send_event(bad_title)
            fake.send_event(bad_failure)
            fake.send_event(connection_event)
            fake.emit_event("ses_good", "session.created", {"title": "Valid after bad"})
            await wait_for_notifications(notifications, 1)
            await asyncio.sleep(0.03)

        assert [n.session_id for n in notifications] == ["ses_good"]
        assert caplog.text.count("session.monitor.event_malformed") == 3
        assert "connection_event" not in caplog.text
        assert fake.subscribe_calls == 1


async def test_unknown_and_duplicate_events_are_idempotent(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        with caplog.at_level(logging.DEBUG):
            fake.emit_event("ses_1", "session.unknown.future", {"foo": "bar"})
            await asyncio.sleep(0.05)
        assert notifications == []
        assert "event_ignored" in caplog.text

        created = make_event(
            "evt_created_dup",
            "session.created",
            {"sessionID": "ses_dup", "title": "Duplicate title"},
            session_id="ses_dup",
        )
        fake.send_event(created)
        fake.send_event(created)
        # Different event ID but same semantic session creation is still deduped.
        fake.emit_event("ses_dup", "session.created", {"title": "Duplicate title"})
        await wait_for_notifications(notifications, 1)
        await asyncio.sleep(0.03)
        assert len(notifications) == 1

        started = make_event(
            "evt_start_dup",
            "session.execution.started",
            {"sessionID": "ses_dup"},
            session_id="ses_dup",
        )
        fake.send_event(started)
        fake.send_event(started)
        await wait_for_notifications(notifications, 2)
        await asyncio.sleep(0.03)
        assert [n.kind for n in notifications].count(SessionEventKind.EXECUTION_STARTED) == 1

        completed = make_event(
            "evt_complete_dup",
            "session.execution.succeeded",
            {"sessionID": "ses_dup"},
            session_id="ses_dup",
        )
        fake.send_event(completed)
        fake.send_event(completed)
        await wait_for_notifications(notifications, 3)
        await asyncio.sleep(0.03)
        assert [n.kind for n in notifications].count(SessionEventKind.EXECUTION_SUCCEEDED) == 1


async def test_startup_baseline_does_not_spam_historical_sessions(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_old"] = FakeSession(
        id="ses_old",
        title="Old idle",
        outcome="succeeded",
        active=False,
    )
    fake.sessions["ses_running_now"] = FakeSession(
        id="ses_running_now",
        title="Already running before startup",
        outcome=None,
        active=True,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.list_sessions_calls and fake.get_active_sessions_calls >= 1)
        await asyncio.sleep(0.05)
        assert notifications == []

        fake.emit_event("ses_new", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        assert notifications[0].session_id == "ses_new"


async def test_sse_disconnect_reconnects_without_duplicate_active_start(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_tui"] = FakeSession(id="ses_tui", title="TUI session", active=False)
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event("ses_tui", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        fake.sessions["ses_tui"].active = True

        with caplog.at_level(logging.INFO):
            fake.disconnect_streams()
            await wait_until(lambda: fake.subscribe_calls >= 2)
            await wait_until(lambda: fake.get_active_sessions_calls >= 2)
            await asyncio.sleep(0.03)
        assert [n.kind for n in notifications].count(SessionEventKind.EXECUTION_STARTED) == 1
        assert "session.monitor" in caplog.text

        fake.emit_event("ses_tui", "session.execution.succeeded")
        await wait_for_notifications(notifications, 2)
        assert notifications[-1].kind is SessionEventKind.EXECUTION_SUCCEEDED


async def test_stream_error_malformed_protocol_reconnects_and_continues(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        with caplog.at_level(logging.WARNING):
            fake.disconnect_streams(OpenCodeProtocolError("malformed SSE frame"))
            await wait_until(lambda: fake.subscribe_calls >= 2)
        assert "stream_failed" in caplog.text
        fake.emit_event("ses_after", "session.created", {"title": "After reconnect"})
        await wait_for_notifications(notifications, 1)
        assert notifications[0].session_id == "ses_after"


async def test_instance_unavailable_at_startup_retries_without_notifications(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.list_sessions_always_error = OpenCodeConnectionError(
        "GET /api/session",
        project_id="blender",
        base_url="http://opencode.test",
        method="GET",
        path="/api/session",
        category="connection refused",
        cause_message="connection refused",
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.subscribe_calls >= 3)
        assert notifications == []
        fake.list_sessions_always_error = None
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event("ses_back", "session.created", {"title": "Back online"})
        await wait_for_notifications(notifications, 1)
        assert notifications[0].session_id == "ses_back"


async def test_multiple_instances_route_notifications_to_correct_project(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(
        tmp_path,
        {"blender": blender, "dotnet": dotnet},
        notifications,
    )

    async with monitor:
        await wait_until(
            lambda: blender.get_active_sessions_calls >= 1 and dotnet.get_active_sessions_calls >= 1
        )
        dotnet.emit_event("ses_dotnet", "session.created", {"title": "Dotnet TUI"})
        blender.emit_event("ses_blender", "session.created", {"title": "Blender TUI"})
        await wait_for_notifications(notifications, 2)
        by_session = {n.session_id: n for n in notifications}
        assert by_session["ses_blender"].project_id == "blender"
        assert by_session["ses_dotnet"].project_id == "dotnet"
        assert by_session["ses_blender"].session_title == "Blender TUI"


async def test_notification_callback_failure_does_not_stop_monitor(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    attempts: list[str] = []

    async def flaky_callback(notification: SessionEventNotification) -> None:
        attempts.append(notification.session_id)
        if notification.session_id == "ses_fail":
            raise RuntimeError("Telegram unavailable")

    monitor = make_monitor(
        tmp_path,
        {"blender": fake},
        callback=flaky_callback,
    )
    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        with caplog.at_level(logging.ERROR):
            fake.emit_event("ses_fail", "session.created", {"title": "Fail"})
            fake.emit_event("ses_ok", "session.created", {"title": "OK"})
            await wait_until(lambda: "ses_ok" in attempts)
        assert "notification_failed" in caplog.text
        assert "Telegram unavailable" in caplog.text


async def test_dedup_state_persists_across_monitor_restart(tmp_path: Path) -> None:
    state_path = tmp_path / "notifications.db"
    fake1 = FakeOpenCodeClient(name="blender")
    notifications1: list[SessionEventNotification] = []
    monitor1 = make_monitor(
        tmp_path,
        {"blender": fake1},
        notifications1,
        state_path=state_path,
    )
    event = make_event(
        "evt_persist",
        "session.execution.started",
        {"sessionID": "ses_persist"},
        session_id="ses_persist",
    )
    async with monitor1:
        await wait_until(lambda: fake1.get_active_sessions_calls >= 1)
        fake1.send_event(event)
        await wait_for_notifications(notifications1, 1)

    fake2 = FakeOpenCodeClient(name="blender")
    notifications2: list[SessionEventNotification] = []
    monitor2 = make_monitor(
        tmp_path,
        {"blender": fake2},
        notifications2,
        state_path=state_path,
    )
    async with monitor2:
        await wait_until(lambda: fake2.get_active_sessions_calls >= 1)
        fake2.send_event(event)
        await asyncio.sleep(0.05)
        assert notifications2 == []


async def test_session_idle_can_reconcile_missed_terminal_event(tmp_path: Path) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_idle"] = FakeSession(
        id="ses_idle",
        title="Idle session",
        outcome="succeeded",
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(tmp_path, {"blender": fake}, notifications)

    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        # Start event was observed, terminal event was missed.
        fake.emit_event("ses_idle", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        fake.emit_event("ses_idle", "session.idle")
        await wait_for_notifications(notifications, 2)
        assert notifications[-1].kind is SessionEventKind.EXECUTION_SUCCEEDED
        assert notifications[-1].outcome == "succeeded"


def assistant_with_content(
    message_id: str,
    content: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": message_id,
        "time": {"created": 10.0},
        "type": "assistant",
        "agent": "build",
        "model": {"id": "model", "providerID": "provider"},
        "content": content,
    }


async def test_completion_summary_excludes_reasoning_tool_and_code_and_truncates(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_summary"] = FakeSession(
        id="ses_summary",
        title="Summary session",
        outcome=None,
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(
        tmp_path,
        {"blender": fake},
        notifications,
        include_completion_summary=True,
        summary_max_chars=120,
    )
    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event("ses_summary", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        assert notifications[0].kind is SessionEventKind.EXECUTION_STARTED
        assert notifications[0].summary is None
        assert "Summary:" not in format_session_event_notification(notifications[0])

        fake.sessions["ses_summary"].messages = [
            {"id": "msg_1", "time": {"created": 1.0}, "type": "user", "text": "do work"},
            assistant_with_content(
                "msg_2",
                [
                    {"type": "reasoning", "text": "PRIVATE_REASONING"},
                    {
                        "type": "tool",
                        "id": "tool_1",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "echo SECRET_TOOL_COMMAND"},
                            "content": [{"type": "text", "text": "SECRET_TOOL_OUTPUT"}],
                        },
                        "time": {"created": 2.0},
                    },
                    {
                        "type": "text",
                        "text": (
                            "Implemented the fix.\n"
                            "```python\nprint('SECRET_CODE_BLOCK')\n```\n"
                            "All tests pass."
                        ),
                    },
                ],
            ),
            {
                "id": "msg_3",
                "time": {"created": 3.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake.emit_event("ses_summary", "session.execution.succeeded")
        await wait_for_notifications(notifications, 2)

    completed = notifications[1]
    assert completed.kind is SessionEventKind.EXECUTION_SUCCEEDED
    assert completed.summary is not None
    assert completed.summary.startswith("Implemented the fix.")
    assert "All tests pass." in completed.summary
    assert len(completed.summary) <= 120
    formatted = format_session_event_notification(completed)
    validate_telegram_html(formatted)
    assert "Summary: Implemented the fix." in formatted
    for forbidden in (
        "PRIVATE_REASONING",
        "SECRET_TOOL_COMMAND",
        "SECRET_TOOL_OUTPUT",
        "SECRET_CODE_BLOCK",
        "print('SECRET_CODE_BLOCK')",
    ):
        assert forbidden not in completed.summary
        assert forbidden not in formatted


async def test_completion_uses_final_assistant_text_only_and_handles_missing_text(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_final"] = FakeSession(
        id="ses_final",
        title="Final answer session",
        outcome=None,
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(
        tmp_path,
        {"blender": fake},
        notifications,
        include_completion_summary=True,
    )
    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event("ses_final", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        fake.sessions["ses_final"].messages = [
            assistant_with_content(
                "msg_early",
                [{"type": "text", "text": "EARLIER_ASSISTANT_ANSWER"}],
            ),
            assistant_with_content(
                "msg_final",
                [{"type": "text", "text": "FINAL_ASSISTANT_ANSWER"}],
            ),
            {
                "id": "msg_idle",
                "time": {"created": 5.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake.emit_event("ses_final", "session.execution.succeeded")
        await wait_for_notifications(notifications, 2)
        assert notifications[1].summary == "FINAL_ASSISTANT_ANSWER"
        assert "EARLIER_ASSISTANT_ANSWER" not in format_session_event_notification(notifications[1])

    fake2 = FakeOpenCodeClient(name="blender")
    fake2.sessions["ses_empty_text"] = FakeSession(
        id="ses_empty_text",
        title="No final text",
        outcome=None,
        active=False,
    )
    notifications2: list[SessionEventNotification] = []
    monitor2 = make_monitor(
        tmp_path,
        {"blender": fake2},
        notifications2,
        include_completion_summary=True,
    )
    async with monitor2:
        await wait_until(lambda: fake2.get_active_sessions_calls >= 1)
        fake2.emit_event("ses_empty_text", "session.execution.started")
        await wait_for_notifications(notifications2, 1)
        fake2.sessions["ses_empty_text"].messages = [
            assistant_with_content(
                "msg_tool_only",
                [
                    {"type": "reasoning", "text": "ONLY_REASONING"},
                    {
                        "type": "tool",
                        "id": "tool_1",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "SECRET_COMMAND"},
                            "content": [{"type": "text", "text": "SECRET_OUTPUT"}],
                        },
                        "time": {"created": 2.0},
                    },
                ],
            ),
            {
                "id": "msg_idle",
                "time": {"created": 5.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake2.emit_event("ses_empty_text", "session.execution.succeeded")
        await wait_for_notifications(notifications2, 2)
    completed = notifications2[1]
    assert completed.summary is None
    formatted = format_session_event_notification(completed)
    validate_telegram_html(formatted)
    assert "Summary:" not in formatted
    assert "ONLY_REASONING" not in formatted
    assert "SECRET_COMMAND" not in formatted
    assert "SECRET_OUTPUT" not in formatted
    assert "Outcome: succeeded" in formatted


async def test_completion_summary_truncates_and_default_is_conservative(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_long"] = FakeSession(
        id="ses_long",
        title="Long summary",
        outcome=None,
        active=False,
    )
    notifications: list[SessionEventNotification] = []
    monitor = make_monitor(
        tmp_path,
        {"blender": fake},
        notifications,
        include_completion_summary=True,
        summary_max_chars=40,
    )
    async with monitor:
        await wait_until(lambda: fake.get_active_sessions_calls >= 1)
        fake.emit_event("ses_long", "session.execution.started")
        await wait_for_notifications(notifications, 1)
        long_text = "A" * 120 + "TAIL_SHOULD_BE_TRUNCATED"
        fake.sessions["ses_long"].messages = [
            assistant_with_content(
                "msg_long",
                [{"type": "text", "text": long_text}],
            ),
            {
                "id": "msg_idle",
                "time": {"created": 5.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ]
        fake.emit_event("ses_long", "session.execution.succeeded")
        await wait_for_notifications(notifications, 2)
    summary = notifications[1].summary
    assert summary is not None
    assert len(summary) <= 40
    assert summary.endswith("…")
    assert "TAIL_SHOULD_BE_TRUNCATED" not in summary
    assert "TAIL_SHOULD_BE_TRUNCATED" not in format_session_event_notification(notifications[1])

    fake2 = FakeOpenCodeClient(name="blender")
    fake2.sessions["ses_default"] = FakeSession(
        id="ses_default",
        title="Default summary off",
        outcome=None,
        active=False,
    )
    notifications2: list[SessionEventNotification] = []
    monitor2 = make_monitor(tmp_path, {"blender": fake2}, notifications2)
    async with monitor2:
        await wait_until(lambda: fake2.get_active_sessions_calls >= 1)
        fake2.emit_event("ses_default", "session.execution.started")
        await wait_for_notifications(notifications2, 1)
        fake2.sessions["ses_default"].messages = [
            assistant_with_content(
                "msg_final",
                [{"type": "text", "text": "DEFAULT_DISABLED_SUMMARY"}],
            ),
        ]
        fake2.emit_event("ses_default", "session.execution.succeeded")
        await wait_for_notifications(notifications2, 2)
        await asyncio.sleep(0.03)
    assert notifications2[1].summary is None
    assert "DEFAULT_DISABLED_SUMMARY" not in format_session_event_notification(notifications2[1])
    assert fake2.get_messages_calls == []


def test_notification_formatting_escapes_dynamic_values_and_validates() -> None:
    notification = SessionEventNotification(
        kind=SessionEventKind.EXECUTION_FAILED,
        project_id="blender",
        session_id="ses_<bad>&",
        session_title="<b>Title</b> & <script>",
        timestamp=0.0,
        origin=SessionOrigin.EXTERNAL_UNKNOWN,
        outcome="failed",
        error="provider_error: <boom> & fail",
    )
    formatted = format_session_event_notification(notification)
    validate_telegram_html(formatted)
    assert "Session: &lt;b&gt;Title&lt;/b&gt; &amp; &lt;script&gt;" in formatted
    assert "Session ID: ses_&lt;bad&gt;&amp;" in formatted
    assert "Error: provider_error: &lt;boom&gt; &amp; fail" in formatted
    assert "Associated Supervisor task: no" in formatted
    assert "<script>" not in formatted
    assert "<boom>" not in formatted


async def test_telegram_proactive_broadcast_handles_failures_and_multiple_users(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from telegram.error import BadRequest

    from telegram_supervisor.telegram_bot import send_session_event_notification

    class FailingBot:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []

        async def send_message(self, **kwargs: Any) -> None:
            chat_id = kwargs["chat_id"]
            if chat_id == 101:
                raise BadRequest("user blocked bot")
            self.sent.append((chat_id, kwargs["text"]))

    notification = SessionEventNotification(
        kind=SessionEventKind.EXECUTION_STARTED,
        project_id="blender",
        session_id="ses_1",
        session_title="<TUI & session>",
        timestamp=1.0,
        origin=SessionOrigin.EXTERNAL_UNKNOWN,
    )
    app = type("FakeApplication", (), {"bot": FailingBot()})()
    with caplog.at_level(logging.ERROR):
        await send_session_event_notification(
            app,
            notification,
            [101, 202],
            secrets=("token",),
        )
    assert "telegram.session_notification.failed" in caplog.text
    assert "chat_id=101" in caplog.text
    assert app.bot.sent and app.bot.sent[0][0] == 202
    assert "&lt;TUI &amp; session&gt;" in app.bot.sent[0][1]
    validate_telegram_html(app.bot.sent[0][1])
