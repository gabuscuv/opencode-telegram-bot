"""Live integration tests against the accepted OpenCode API mock.

Set ``OPENCODE_MOCK_BASE_URL`` to a running mock (with
``OPENCODE_MOCK_ENABLE_ADMIN=true``) to run these tests. Otherwise the module
is skipped so the normal test suite stays independent.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path

import httpx
import pytest

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.notification_state import NotificationStateStore
from telegram_supervisor.opencode_client import HttpOpenCodeClient
from telegram_supervisor.opencode_errors import OpenCodeHTTPError
from telegram_supervisor.opencode_models import AssistantMessage, OpenCodeEvent
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.session_monitor import (
    SessionEventKind,
    SessionEventMonitor,
    SessionEventNotification,
)
from telegram_supervisor.session_state import (
    SessionActivityState,
    resolve_session_activity,
)
from telegram_supervisor.supervisor import Supervisor
from tests.support import wait_until

MOCK_BASE_URL = os.environ.get("OPENCODE_MOCK_BASE_URL")
pytestmark = pytest.mark.skipif(
    not MOCK_BASE_URL,
    reason="Set OPENCODE_MOCK_BASE_URL to run live mock integration tests",
)


def make_client() -> HttpOpenCodeClient:
    assert MOCK_BASE_URL is not None
    project = ProjectConfig(
        id="integration-mock",
        base_url=MOCK_BASE_URL,
        request_timeout_seconds=5.0,
    )
    return HttpOpenCodeClient(project)


async def set_scenario(scenario: str, session_id: str | None = None) -> None:
    assert MOCK_BASE_URL is not None
    payload: dict[str, str] = {"scenario": scenario}
    if session_id is not None:
        payload["session_id"] = session_id
    async with httpx.AsyncClient(
        base_url=MOCK_BASE_URL,
        timeout=5.0,
        trust_env=False,
    ) as admin:
        response = await admin.post("/_mock/scenario", json=payload)
    assert response.status_code == 200, response.text


async def collect_session_events(
    events: AsyncIterator[OpenCodeEvent],
    session_id: str,
    *,
    until_type: str = "session.idle",
    timeout: float = 10.0,
) -> list[OpenCodeEvent]:
    collected: list[OpenCodeEvent] = []
    async with asyncio.timeout(timeout):
        async for event in events:
            if event.session_id != session_id:
                continue
            collected.append(event)
            if event.type == until_type:
                return collected
    raise AssertionError(f"Timed out waiting for {until_type} for {session_id}")


async def test_server_info() -> None:
    async with make_client() as client:
        info = await client.get_server_info()

    assert info.version == "2.6.7"
    assert info.pid >= 0
    assert info.urls
    assert isinstance(info.paths.tmp, str)


async def test_session_creation_and_missing_or_invalid_errors() -> None:
    async with make_client() as client:
        untitled = await client.create_session()
        titled = await client.create_session(title="integration-session")
        fetched = await client.get_session(titled.id)

        assert untitled.id.startswith("ses")
        assert titled.id.startswith("ses")
        assert fetched.id == titled.id
        assert fetched.title == "integration-session"
        assert fetched.outcome is None

        with pytest.raises(OpenCodeHTTPError) as missing:
            await client.get_session("ses_missing")
        assert missing.value.status_code == 404
        assert missing.value.tag == "SessionNotFoundError"
        assert missing.value.body is not None
        assert missing.value.body.get("sessionID") == "ses_missing"

        with pytest.raises(OpenCodeHTTPError) as invalid:
            await client.get_session("bad")
        assert invalid.value.status_code == 400
        assert invalid.value.tag == "InvalidRequestError"

        with pytest.raises(OpenCodeHTTPError) as missing_prompt:
            await client.send_prompt("ses_missing", "hello")
        assert missing_prompt.value.status_code == 404
        assert missing_prompt.value.tag == "SessionNotFoundError"

        with pytest.raises(OpenCodeHTTPError) as missing_messages:
            await client.get_messages("ses_missing")
        assert missing_messages.value.status_code == 404
        assert missing_messages.value.tag == "SessionNotFoundError"

        with pytest.raises(OpenCodeHTTPError) as missing_interrupt:
            await client.interrupt("ses_missing")
        assert missing_interrupt.value.status_code == 404
        assert missing_interrupt.value.tag == "SessionNotFoundError"


async def test_active_session_activity_lifecycle() -> None:
    await set_scenario("never_complete")
    try:
        async with make_client() as client:
            session = await client.create_session(title="activity lifecycle")
            active = await client.get_active_sessions()
            assert session.id not in active

            accepted = await client.send_prompt(session.id, "stay running")
            assert accepted.session_id == session.id
            active = await client.get_active_sessions()
            assert active == {session.id: "running"}

            info = await client.get_session(session.id)
            running = resolve_session_activity(info, active_sessions=active)
            assert running.state is SessionActivityState.RUNNING

            assert await client.interrupt(session.id) is True
            active = await client.get_active_sessions()
            assert session.id not in active
            info = await client.get_session(session.id)
            interrupted = resolve_session_activity(info, active_sessions=active)
            assert interrupted.state is SessionActivityState.INTERRUPTED
    finally:
        await set_scenario("success")


async def test_session_event_monitor_notifies_external_tui_session(
    tmp_path: Path,
) -> None:
    await set_scenario("success")
    notifications: list[SessionEventNotification] = []

    async def on_notification(notification: SessionEventNotification) -> None:
        notifications.append(notification)

    async with SessionEventMonitor(
        [
            ProjectConfig(
                id="blender",
                base_url=MOCK_BASE_URL,  # type: ignore[arg-type]
                request_timeout_seconds=5.0,
            )
        ],
        state_store=NotificationStateStore(str(tmp_path / "notifications.db")),
        on_notification=on_notification,
        initial_backoff=0.05,
        max_backoff=0.2,
        backoff_jitter=0.0,
    ) as monitor:
        await monitor.wait_until_ready(timeout=5.0)
        async with make_client() as external_client:
            session = await external_client.create_session(title="TUI live session <tag>")
            await external_client.send_prompt(session.id, "hello from external client")

            def all_received() -> bool:
                kinds = {
                    notification.kind
                    for notification in notifications
                    if notification.session_id == session.id
                }
                return {
                    SessionEventKind.SESSION_CREATED,
                    SessionEventKind.EXECUTION_STARTED,
                    SessionEventKind.EXECUTION_SUCCEEDED,
                } <= kinds

            await wait_until(all_received, timeout=5.0)
        await asyncio.sleep(0.05)
        session_notifications = [
            notification for notification in notifications if notification.session_id == session.id
        ]
        assert [n.kind for n in session_notifications].count(SessionEventKind.SESSION_CREATED) == 1
        assert [n.kind for n in session_notifications].count(
            SessionEventKind.EXECUTION_STARTED
        ) == 1
        assert [n.kind for n in session_notifications].count(
            SessionEventKind.EXECUTION_SUCCEEDED
        ) == 1
        assert all(n.project_id == "blender" for n in session_notifications)
        assert session_notifications[0].origin.value == "External / origin unknown"


async def test_prompt_success_lifecycle_and_messages() -> None:
    async with make_client() as client:
        async with aclosing(client.subscribe_events()) as events:
            connected = await anext(events)
            assert connected.type == "server.connected"
            assert connected.id.startswith("evt_")
            assert connected.data["stream"].startswith("stream_")

            session = await client.create_session(title="integration-success")
            accepted = await client.send_prompt(session.id, "hello integration")
            assert accepted.session_id == session.id
            assert accepted.payload.text == "hello integration"
            assert accepted.type == "user"

            collected = await collect_session_events(events, session.id)

        event_types = [event.type for event in collected]
        assert "session.execution.started" in event_types
        assert "session.execution.failed" not in event_types
        assert event_types.index("session.execution.started") < event_types.index(
            "session.execution.succeeded"
        )
        assert event_types[-1] == "session.idle"

        completed = await client.get_session(session.id)
        assert completed.outcome == "succeeded"

        messages = await client.get_messages(session.id)
        assert messages.cursor.previous is None
        assert messages.cursor.next is None
        assert messages.assistant_texts == ["Mock reply: hello integration"]
        assert any(isinstance(message, AssistantMessage) for message in messages.data)
        idle = messages.latest_idle
        assert idle is not None
        assert idle.outcome == "succeeded"
        assert idle.error is None


async def test_failure_scenario_lifecycle_and_messages() -> None:
    async with make_client() as client:
        session = await client.create_session(title="integration-failure")
        await set_scenario("failure", session.id)

        async with aclosing(client.subscribe_events()) as events:
            connected = await anext(events)
            assert connected.type == "server.connected"

            accepted = await client.send_prompt(session.id, "fail please")
            assert accepted.session_id == session.id
            all_collected = await collect_session_events(events, session.id)

        collected = [
            event
            for event in all_collected
            if event.type in {"session.execution.failed", "session.idle"}
        ]
        assert [event.type for event in collected] == [
            "session.execution.failed",
            "session.idle",
        ]
        failed_event = collected[0]
        assert failed_event.error == {
            "type": "mock_failure",
            "message": "Mock execution failed",
        }
        assert failed_event.session_id == session.id

        failed_session = await client.get_session(session.id)
        assert failed_session.outcome == "failed"

        messages = await client.get_messages(session.id)
        assert messages.assistant_texts == []
        idle = messages.latest_idle
        assert idle is not None
        assert idle.outcome == "failed"
        assert idle.error is not None
        assert idle.error.type == "mock_failure"
        assert idle.error.message == "Mock execution failed"


async def test_slow_scenario_and_types_filter() -> None:
    async with make_client() as client:
        session = await client.create_session(title="integration-slow")
        await set_scenario("slow", session.id)

        async with aclosing(client.subscribe_events()) as events:
            connected = await anext(events)
            assert connected.type == "server.connected"

            accepted = await client.send_prompt(session.id, "slow prompt")
            assert accepted.session_id == session.id
            all_collected = await collect_session_events(events, session.id)

        collected = [
            event
            for event in all_collected
            if event.type
            in {
                "session.execution.started",
                "session.execution.succeeded",
                "session.idle",
            }
        ]
        assert [event.type for event in collected] == [
            "session.execution.started",
            "session.execution.succeeded",
            "session.idle",
        ]

        completed = await client.get_session(session.id)
        assert completed.outcome == "succeeded"
        messages = await client.get_messages(session.id)
        assert messages.assistant_texts == ["Mock reply: slow prompt"]


async def test_never_complete_scenario_interrupt_and_messages() -> None:
    async with make_client() as client:
        session = await client.create_session(title="integration-never-complete")
        await set_scenario("never_complete", session.id)

        async with aclosing(client.subscribe_events()) as events:
            connected = await anext(events)
            assert connected.type == "server.connected"

            accepted = await client.send_prompt(session.id, "never finish")
            assert accepted.session_id == session.id
            started_all = await collect_session_events(
                events,
                session.id,
                until_type="session.execution.started",
            )
            started = [event for event in started_all if event.type == "session.execution.started"]
            assert [event.type for event in started] == ["session.execution.started"]

            assert await client.interrupt(session.id) is True
            interrupted_all = await collect_session_events(events, session.id)

        interrupted = [
            event
            for event in interrupted_all
            if event.type in {"session.execution.interrupted", "session.idle"}
        ]
        assert [event.type for event in interrupted] == [
            "session.execution.interrupted",
            "session.idle",
        ]
        assert interrupted[0].data.get("reason") == "user"
        assert await client.interrupt(session.id) is False

        final_session = await client.get_session(session.id)
        assert final_session.outcome == "interrupted"

        messages = await client.get_messages(session.id)
        idle = messages.latest_idle
        assert idle is not None
        assert idle.outcome == "interrupted"
        assert idle.error is None


def make_supervisor(
    tmp_path: Path,
    *,
    project_ids: tuple[str, ...] = ("blender",),
) -> Supervisor:
    assert MOCK_BASE_URL is not None
    projects = [
        ProjectConfig(
            id=project_id,
            base_url=MOCK_BASE_URL,
            request_timeout_seconds=5.0,
        )
        for project_id in project_ids
    ]
    store = TaskStore(str(tmp_path / "supervisor-tasks.db"))
    store.initialize()
    return Supervisor(
        projects,
        store,
        reconnect_delay=0.05,
    )


async def test_supervisor_success_end_to_end(tmp_path: Path) -> None:
    await set_scenario("success")
    notifications: list[tuple[str, str]] = []

    def on_change(task: Task) -> None:
        notifications.append((task.status.value, task.result or ""))

    supervisor = make_supervisor(tmp_path, project_ids=("blender",))
    supervisor.set_task_change_callback(on_change)
    async with supervisor:
        submitted = await supervisor.submit_task(
            "blender",
            101,
            "integration supervisor success",
        )
        completed = await supervisor.wait_for_task(submitted.id, timeout=10.0)

        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.outcome == "succeeded"
        assert completed.result == "Mock reply: integration supervisor success"
        assert completed.session_id is not None
        assert completed.session_id.startswith("ses")
        assert completed.error is None
        assert ("SUCCEEDED", "Mock reply: integration supervisor success") in notifications

    reopened = TaskStore(str(tmp_path / "supervisor-tasks.db"))
    reopened.initialize()
    persisted = reopened.get(submitted.id)
    assert persisted is not None
    assert persisted.status is TaskStatus.SUCCEEDED
    assert persisted.result == "Mock reply: integration supervisor success"
    reopened.close()


async def test_supervisor_failure_scenario(tmp_path: Path) -> None:
    await set_scenario("failure")
    try:
        supervisor = make_supervisor(tmp_path, project_ids=("blender",))
        async with supervisor:
            submitted = await supervisor.submit_task(
                "blender",
                101,
                "integration supervisor failure",
            )
            failed = await supervisor.wait_for_task(submitted.id, timeout=10.0)

        assert failed.status is TaskStatus.FAILED
        assert failed.outcome == "failed"
        assert failed.error == "mock_failure: Mock execution failed"
        assert failed.result is None
    finally:
        await set_scenario("success")


async def test_supervisor_never_complete_interrupt_and_slot_release(
    tmp_path: Path,
) -> None:
    await set_scenario("never_complete")
    try:
        supervisor = make_supervisor(tmp_path, project_ids=("blender",))
        async with supervisor:
            first = await supervisor.submit_task(
                "blender",
                101,
                "integration never complete",
            )
            await wait_until(
                lambda: supervisor.get_task(first.id).status is TaskStatus.RUNNING,
                timeout=5.0,
            )
            interrupting = await supervisor.request_interrupt(first.id)
            assert interrupting.status in (
                TaskStatus.INTERRUPTING,
                TaskStatus.INTERRUPTED,
            )
            interrupted = await supervisor.wait_for_task(first.id, timeout=10.0)
            assert interrupted.status is TaskStatus.INTERRUPTED
            assert interrupted.outcome == "interrupted"
            assert interrupted.result is None

            await set_scenario("success")
            second = await supervisor.submit_task(
                "blender",
                101,
                "after interrupt",
            )
            completed = await supervisor.wait_for_task(second.id, timeout=10.0)
            assert completed.status is TaskStatus.SUCCEEDED
            assert completed.result == "Mock reply: after interrupt"
    finally:
        await set_scenario("success")


async def test_supervisor_cross_project_concurrency_and_serialization(
    tmp_path: Path,
) -> None:
    await set_scenario("slow")
    try:
        supervisor = make_supervisor(
            tmp_path,
            project_ids=("blender", "dotnet"),
        )
        async with supervisor:
            blender_first = await supervisor.submit_task(
                "blender",
                101,
                "blender first",
            )
            blender_second = await supervisor.submit_task(
                "blender",
                101,
                "blender second",
            )
            dotnet_first = await supervisor.submit_task(
                "dotnet",
                202,
                "dotnet first",
            )

            await wait_until(
                lambda: (
                    supervisor.get_task(blender_first.id).status is TaskStatus.RUNNING
                    and supervisor.get_task(dotnet_first.id).status is TaskStatus.RUNNING
                ),
                timeout=5.0,
            )
            assert supervisor.get_task(blender_second.id).status is TaskStatus.QUEUED

            blender_done = await supervisor.wait_for_task(blender_first.id, timeout=10.0)
            assert blender_done.status is TaskStatus.SUCCEEDED
            await wait_until(
                lambda: (
                    supervisor.get_task(blender_second.id).status
                    in (TaskStatus.RUNNING, TaskStatus.SUCCEEDED)
                ),
                timeout=5.0,
            )
            blender_second_done = await supervisor.wait_for_task(
                blender_second.id,
                timeout=10.0,
            )
            dotnet_done = await supervisor.wait_for_task(dotnet_first.id, timeout=10.0)

        assert blender_second_done.status is TaskStatus.SUCCEEDED
        assert blender_second_done.result == "Mock reply: blender second"
        assert dotnet_done.status is TaskStatus.SUCCEEDED
        assert dotnet_done.result == "Mock reply: dotnet first"
    finally:
        await set_scenario("success")


async def test_supervisor_recovery_reconciles_terminal_mock_session(
    tmp_path: Path,
) -> None:
    await set_scenario("success")
    assert MOCK_BASE_URL is not None
    project = ProjectConfig(
        id="blender",
        base_url=MOCK_BASE_URL,
        request_timeout_seconds=5.0,
    )
    async with HttpOpenCodeClient(project) as client:
        session = await client.create_session(title="recovery session")
        await client.send_prompt(session.id, "task completed before restart")
        async with asyncio.timeout(10.0):
            while True:
                info = await client.get_session(session.id)
                if info.outcome == "succeeded":
                    break
                await asyncio.sleep(0.01)

    store = TaskStore(str(tmp_path / "supervisor-tasks.db"))
    store.initialize()
    task = Task.create(
        task_id="task-recovery-live",
        project_id="blender",
        requester_telegram_id=101,
        prompt="task completed before restart",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session(session.id)
    task.transition_to(TaskStatus.RUNNING)
    store.upsert(task)
    store.close()

    supervisor = make_supervisor(tmp_path, project_ids=("blender",))
    async with supervisor:
        recovered = supervisor.get_task(task.id)
        assert recovered is not None
        assert recovered.status is TaskStatus.SUCCEEDED
        assert recovered.result == "Mock reply: task completed before restart"
        assert recovered.outcome == "succeeded"
        assert recovered.session_id == session.id
