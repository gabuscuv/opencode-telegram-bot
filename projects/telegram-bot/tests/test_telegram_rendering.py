from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import (
    HELP_TEXT,
    START_TEXT,
    CommandService,
    format_task_notification,
    format_task_status,
)
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import OpenCodeProtocolError
from telegram_supervisor.opencode_models import SessionMessages
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.session_history import (
    analyze_messages,
    format_completion_details,
)
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_formatting import (
    TelegramFormattingError,
    blockquote,
    bold,
    code,
    escape_html,
    link,
    render_telegram_chunks,
    validate_telegram_html,
)
from tests.support import FakeOpenCodeClient, FakeSession, make_project, wait_until


class StubSupervisor:
    def __init__(self, projects: list[str]) -> None:
        self.projects = projects

    def list_projects(self) -> list[str]:
        return list(self.projects)


def make_supervisor(
    tmp_path: Path,
    fakes: dict[str, FakeOpenCodeClient],
) -> tuple[Supervisor, TaskStore]:
    projects = [make_project(project_id) for project_id in fakes]
    store = TaskStore(str(tmp_path / "tasks.db"))
    store.initialize()
    supervisor = Supervisor(
        projects,
        store,
        client_factory=lambda project: fakes[project.id],
        reconnect_delay=0.01,
    )
    return supervisor, store


def make_service(supervisor: Any, allowed: list[int] | None = None) -> CommandService:
    return CommandService(supervisor, TelegramAuthorization(allowed or [101]))


def special_messages() -> list[dict[str, Any]]:
    return [
        {
            "id": "msg_1",
            "time": {"created": 1.0},
            "type": "user",
            "text": "Prompt with <script>alert('x')</script> & \"quotes\"",
        },
        {
            "id": "msg_2",
            "time": {"created": 2.0},
            "type": "assistant",
            "agent": "build",
            "model": {"id": "model", "providerID": "provider"},
            "content": [
                {
                    "type": "tool",
                    "id": "tool_1",
                    "name": "edit",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": 'src/<bad>&"file".py'},
                        "content": [{"type": "text", "text": "updated"}],
                    },
                    "time": {"created": 2.0},
                },
                {
                    "type": "tool",
                    "id": "tool_2",
                    "name": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "pytest -q && echo '<ok>'"},
                        "content": [{"type": "text", "text": '1 passed\nOutput: <tag> & "quoted"'}],
                    },
                    "time": {"created": 3.0},
                },
                {
                    "type": "text",
                    "text": (
                        "Implemented in `src/app.py`.\n"
                        "```python\nif a < b and c & d:\n    print('ok')\n```\n"
                        "<b>XML</b> & Markdown **bold**\n"
                        "End with <project> & <tag>."
                    ),
                },
            ],
        },
        {
            "id": "msg_3",
            "time": {"created": 4.0},
            "type": "idle",
            "outcome": "succeeded",
        },
    ]


def test_start_and_help_are_valid_telegram_html() -> None:
    validate_telegram_html(START_TEXT)
    validate_telegram_html(HELP_TEXT)
    assert "&lt;project&gt;" in START_TEXT
    assert "&lt;project&gt;" in HELP_TEXT
    assert "/sessions" in HELP_TEXT and "/history" in START_TEXT


async def test_task_status_and_cancel_commands_are_valid_telegram_html(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.create_session_gate = asyncio.Event()
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        ack = await service.handle_message(101, "/task blender Do <work> & test")
        validate_telegram_html(ack)
        assert "Do &lt;work&gt; &amp; test" in ack

        tasks = supervisor.list_tasks()
        task_id = tasks[0].id
        await wait_until(lambda: len(blender.create_session_calls) == 1)
        first_status = await service.handle_message(101, f"/status {task_id}")
        validate_telegram_html(first_status)
        assert "Do &lt;work&gt; &amp; test" in first_status

        second_ack = await service.handle_message(101, "/task blender second <task>")
        validate_telegram_html(second_ack)
        second_task = [task for task in supervisor.list_tasks() if task.id != task_id][0]
        cancelled = await service.handle_message(101, f"/cancel {second_task.id}")
        validate_telegram_html(cancelled)
        assert "Cancelled queued task" in cancelled

        dispatcher_cancel = await service.handle_message(101, f"/cancel {task_id}")
        validate_telegram_html(dispatcher_cancel)
        assert dispatcher_cancel.startswith("Cannot cancel task:")

        blender.create_session_gate.set()
        await wait_until(lambda: len(blender.prompt_calls) == 1)
        running = supervisor.get_task(task_id)
        assert running is not None
        blender.emit_event(
            blender.prompt_calls[0][0],
            "session.execution.started",
            {"sessionID": blender.prompt_calls[0][0]},
        )
        await wait_until(lambda: supervisor.get_task(task_id).status is TaskStatus.RUNNING)
        running_status = await service.handle_message(101, f"/status {task_id}")
        validate_telegram_html(running_status)
        assert f"Task: {task_id}" in running_status


def test_central_html_helpers_escape_and_validate() -> None:
    assert escape_html('<tag> & "q"') == '&lt;tag&gt; &amp; "q"'
    assert bold("<b>x</b> & y") == "<b>&lt;b&gt;x&lt;/b&gt; &amp; y</b>"
    assert code("a < b & c") == "<code>a &lt; b &amp; c</code>"
    assert blockquote("<q>") == "<blockquote>&lt;q&gt;</blockquote>"
    rendered = link("Open <docs>", "https://example.test/?a=1&b=2")
    assert "&lt;docs&gt;" in rendered
    assert 'href="https://example.test/?a=1&amp;b=2"' in rendered
    validate_telegram_html(rendered)
    validate_telegram_html(f"<b>{bold('nested')}</b>")

    with pytest.raises(TelegramFormattingError):
        validate_telegram_html("Use /sessions <project>")
    with pytest.raises(TelegramFormattingError):
        validate_telegram_html("Tom & Jerry")
    with pytest.raises(TelegramFormattingError):
        validate_telegram_html("<b>unclosed")
    with pytest.raises(TelegramFormattingError):
        validate_telegram_html("<b><i>bad</b></i>")
    with pytest.raises(TelegramFormattingError):
        validate_telegram_html("<script>alert(1)</script>")
    with pytest.raises(TelegramFormattingError):
        link("bad", "javascript:alert(1)")


def test_chunks_are_independently_valid_and_preserve_entities_and_tags() -> None:
    long_message = (
        "<b>Heading &amp; details</b>\n"
        + "<i>" * 1
        + ("Line with &lt;tag&gt; &amp; text &quot;quoted&quot;\n" * 400)
        + "</i>\n"
        + "<pre>"
        + escape_html("x < y && z > 0\n") * 200
        + "</pre>"
    )
    chunks = render_telegram_chunks(long_message, max_length=500)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 500
        validate_telegram_html(chunk)
        assert chunk.count("<b>") == chunk.count("</b>")
        assert chunk.count("<i>") == chunk.count("</i>")
        assert chunk.count("<pre>") == chunk.count("</pre>")
    # No split in the middle of an entity such as &amp; or &lt;.
    for chunk in chunks:
        assert not chunk.endswith("&")
        assert "&amp" not in chunk.replace("&amp;", "")
        assert "&lt" not in chunk.replace("&lt;", "")


async def test_projects_command_escapes_project_names() -> None:
    supervisor = StubSupervisor(["bl<&>nder", "dotnet<tag>"])
    service = make_service(supervisor)
    reply = await service.handle_message(101, "/projects")
    validate_telegram_html(reply)
    assert "&lt;" in reply and "&gt;" in reply and "&amp;" in reply
    assert "<tag>" not in reply


async def test_session_commands_escape_all_open_code_content(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    session_id = "ses_<id>&amp"
    blender.sessions[session_id] = FakeSession(
        id=session_id,
        title="<b>Configure & <script>alert(1)</script></b>",
        outcome="succeeded",
        updated_at=200.0,
        messages=special_messages(),
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        listing = await service.handle_message(101, "/sessions blender")
        validate_telegram_html(listing)
        assert "&lt;b&gt;Configure &amp; &lt;script&gt;" in listing
        assert "<script>" not in listing
        assert "Session: ses_&lt;id&gt;&amp;amp" in listing

        full_id = session_id
        session_reply = await service.handle_message(101, f"/session blender {full_id}")
        validate_telegram_html(session_reply)
        assert "Title: &lt;b&gt;Configure &amp; &lt;script&gt;" in session_reply
        assert 'src/&lt;bad&gt;&amp;"file".py' in session_reply
        assert "<script>" not in session_reply
        assert "<b>XML</b>" not in session_reply

        history = await service.handle_message(101, f"/history blender {full_id} 10")
        validate_telegram_html(history)
        assert "&lt;script&gt;" in history
        assert 'src/&lt;bad&gt;&amp;"file".py' in history
        assert "pytest -q &amp;&amp; echo '&lt;ok&gt;'" in history
        assert 'Output: &lt;tag&gt; &amp; "quoted"' in history
        assert "&lt;b&gt;XML&lt;/b&gt; &amp; Markdown **bold**" in history
        assert "if a &lt; b and c &amp; d:" in history
        assert "<script>" not in history
        assert "<project>" not in history
        assert "<tag>" not in history


async def test_session_error_reply_escapes_protocol_details(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.list_sessions_always_error = OpenCodeProtocolError(
        "Malformed <response> & <project> field",
        project_id="blender",
        base_url="http://opencode.test",
        method="GET",
        path="/api/session",
        response_excerpt="<raw> & broken",
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        reply = await service.handle_message(101, "/sessions blender")
        validate_telegram_html(reply)
        assert "Could not list sessions for project 'blender'" in reply
        assert "Project: blender" in reply
        assert "Endpoint: GET /api/session" in reply
        assert "Target instance: http://opencode.test" in reply
        assert "&lt;response&gt; &amp; &lt;project&gt;" in reply
        assert "&lt;raw&gt; &amp; broken" in reply
        assert "Trigger" not in reply
        assert "<response>" not in reply
        assert "<raw>" not in reply


async def test_completion_and_status_notifications_are_valid_telegram_html() -> None:
    messages = SessionMessages.model_validate(
        {"data": special_messages(), "cursor": {"previous": None, "next": None}}
    )
    summary = analyze_messages(messages)
    report = format_completion_details(summary, include_fallback=True)
    task = Task.create(
        task_id="task-<id>&",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Do <work> & report it",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_<id>&")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(
        TaskStatus.SUCCEEDED,
        outcome="succeeded",
        result=summary.final_response,
        completion_report=report,
    )

    notification = format_task_notification(task)
    validate_telegram_html(notification)
    assert "&lt;work&gt; &amp; report it" in notification
    assert 'src/&lt;bad&gt;&amp;"file".py' in notification
    assert '&lt;tag&gt; &amp; "quoted"' in notification
    assert "&lt;b&gt;XML&lt;/b&gt; &amp; Markdown" in notification
    assert "<script>" not in notification
    assert "<tag>" not in notification

    status = format_task_status(task)
    validate_telegram_html(status)
    assert "&lt;work&gt; &amp; report it" in status
    assert "<script>" not in status


async def test_long_history_splits_into_valid_telegram_chunks(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    long_text = "History output with <tag> & entities &amp; repeated. " * 20
    messages = [
        {
            "id": f"msg_{index}",
            "time": {"created": float(index)},
            "type": "assistant",
            "agent": "build",
            "model": {"id": "model", "providerID": "provider"},
            "content": [{"type": "text", "text": f"Message {index}: {long_text}"}],
        }
        for index in range(1, 9)
    ]
    blender.sessions["ses_long"] = FakeSession(
        id="ses_long",
        title="Long history",
        messages=messages,
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        reply = await service.handle_message(101, "/history blender ses_long 5")

    chunks = render_telegram_chunks(reply)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 4096
        validate_telegram_html(chunk)
    assert any(
        "Message 8: History output with &lt;tag&gt; &amp; entities &amp;amp; repeated." in chunk
        for chunk in chunks
    )


async def test_long_completion_notification_splits_into_valid_chunks() -> None:
    task = Task.create(
        task_id="task-long",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Long task",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_long")
    task.transition_to(TaskStatus.RUNNING)
    long_result = ("Details with <special> & characters and `code`.\n" * 300).strip()
    task.transition_to(
        TaskStatus.SUCCEEDED,
        outcome="succeeded",
        result=long_result,
        completion_report="Files created or modified:\n- src/<file>&name.py",
    )
    notification = format_task_notification(task)
    chunks = render_telegram_chunks(notification)
    assert len(chunks) > 1
    assert all(len(chunk) <= 4096 for chunk in chunks)
    for chunk in chunks:
        validate_telegram_html(chunk)
    assert any("src/&lt;file&gt;&amp;name.py" in chunk for chunk in chunks)
    assert any("Details with &lt;special&gt; &amp; characters" in chunk for chunk in chunks)
