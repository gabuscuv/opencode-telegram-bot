from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from telegram.error import BadRequest

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import CommandService, format_task_notification
from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.diagnostics import (
    format_error_for_user,
    redact_url,
    sanitize_diagnostic_text,
)
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_client import HttpOpenCodeClient
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_bot import (
    handle_application_error,
    send_task_notification,
)
from telegram_supervisor.telegram_formatting import validate_telegram_html
from tests.support import (
    FakeOpenCodeClient,
    FakeSession,
    make_project,
    make_store,
    wait_until,
)

PASSWORD = "super-secret-password"
TOKEN = "123456:telegram-secret-token"


def make_client(handler: object, **overrides: object) -> HttpOpenCodeClient:
    data: dict[str, object] = {
        "id": "blender",
        "base_url": "http://opencode.test:4096",
        "request_timeout_seconds": 2.5,
    }
    data.update(overrides)
    project = ProjectConfig.model_validate(data)
    return HttpOpenCodeClient(project, transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def make_service(supervisor: object) -> CommandService:
    return CommandService(
        supervisor,  # type: ignore[arg-type]
        TelegramAuthorization([101]),
    )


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


def test_redact_url_and_sanitize_diagnostic_text() -> None:
    url = "http://user:pass@opencode.test:4096/api?token=abc&limit=5&api_key=xyz"
    redacted = redact_url(url)
    assert redacted == "http://opencode.test:4096/api?token=***&limit=5&api_key=***"
    assert "user" not in redacted
    assert "pass" not in redacted
    assert "abc" not in redacted

    text = sanitize_diagnostic_text(
        f"failed for {url} with password={PASSWORD} Authorization: Bearer topsecret",
        secrets=(PASSWORD,),
    )
    assert PASSWORD not in text
    assert "user:pass" not in text
    assert "token=abc" not in text
    assert "topsecret" not in text
    assert "password=***" in text
    assert "Authorization: Bearer ***" in text


async def test_connection_refused_error_has_context_and_no_secret_leak() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connection refused for {PASSWORD}")

    async with make_client(
        handler,
        base_url="http://user:urlpass@opencode.test:4096",
        username="opencode",
        password=PASSWORD,
    ) as client:
        with pytest.raises(OpenCodeConnectionError) as exc_info:
            await client.list_sessions()

    error = exc_info.value
    assert error.project_id == "blender"
    assert error.base_url is not None
    assert error.base_url.rstrip("/") == "http://opencode.test:4096"
    assert error.method == "GET"
    assert error.path == "/api/session"
    assert error.category == "connection refused"
    assert error.retried is False
    message = str(error)
    assert "project 'blender'" in message
    assert "http://opencode.test:4096" in message
    assert "GET /api/session" in message
    assert "connection refused" in message
    assert "not retried" in message
    assert PASSWORD not in message
    assert "urlpass" not in message

    user_text = format_error_for_user(
        "Could not list sessions for project 'blender'",
        error,
        project_id="blender",
        operation="Session listing",
        diagnostic_ref="sessions:blender",
    )
    assert "Project: blender" in user_text
    assert "Target instance: http://opencode.test:4096" in user_text
    assert "Endpoint: GET /api/session" in user_text
    assert "connection refused" in user_text
    assert "Check that the blender OpenCode instance is running and reachable." in user_text
    assert "Diagnostic reference: sessions:blender" in user_text
    assert PASSWORD not in user_text


async def test_dns_and_tls_categories_and_advice() -> None:
    async def dns_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno -2] Name or service not known")

    async with make_client(dns_handler) as client:
        with pytest.raises(OpenCodeConnectionError) as dns_info:
            await client.get_server_info()
    assert dns_info.value.category == "DNS resolution failed"
    dns_text = format_error_for_user("Probe failed", dns_info.value, project_id="blender")
    assert "DNS resolution failed" in dns_text
    assert "hostname and DNS/network reachability" in dns_text

    async def tls_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    async with make_client(tls_handler) as client:
        with pytest.raises(OpenCodeConnectionError) as tls_info:
            await client.get_server_info()
    assert tls_info.value.category == "TLS/certificate error"
    tls_text = format_error_for_user("Probe failed", tls_info.value, project_id="blender")
    assert "TLS/certificate error" in tls_text
    assert "TLS certificate/configuration" in tls_text


async def test_timeout_error_includes_duration_category_and_retry_status() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeTimeoutError) as exc_info:
            await client.get_server_info()

    error = exc_info.value
    assert error.project_id == "blender"
    assert error.method == "GET"
    assert error.path == "/api/info"
    assert error.category == "read timeout"
    assert error.timeout_seconds == 2.5
    assert error.retried is False
    message = str(error)
    assert "timed out after 2.5s" in message
    assert "project 'blender'" in message
    assert "GET /api/info" in message
    assert "not retried" in message

    user_text = format_error_for_user("Probe failed", error, project_id="blender")
    assert "timed out after 2.5s" in user_text
    assert "request_timeout_seconds" in user_text


@pytest.mark.parametrize(
    ("status", "tag", "expected_advice"),
    [
        (401, "UnauthorizedError", "username/password"),
        (403, "ForbiddenError", "authorization"),
        (404, "SessionNotFoundError", "still exists"),
        (500, "UnknownError", "server error"),
    ],
)
async def test_http_errors_include_status_body_excerpt_and_advice(
    status: int,
    tag: str,
    expected_advice: str,
) -> None:
    body = {
        "_tag": tag,
        "message": f"failure at /api/session with {PASSWORD}",
        "debug": f"raw response <{PASSWORD}>",
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    async with make_client(handler, username="opencode", password=PASSWORD) as client:
        with pytest.raises(OpenCodeHTTPError) as exc_info:
            await client.get_server_info()

    error = exc_info.value
    assert error.status_code == status
    assert error.tag == tag
    assert error.project_id == "blender"
    assert error.method == "GET"
    assert error.path == "/api/info"
    assert error.retried is False
    assert error.response_excerpt is not None
    assert "raw response" in error.response_excerpt
    assert PASSWORD not in error.response_excerpt
    assert PASSWORD not in str(error)
    assert "not retried" in str(error)

    user_text = format_error_for_user(
        "Request failed",
        error,
        project_id="blender",
        operation="Server info",
    )
    assert f"HTTP status: {status} ({tag})" in user_text
    assert "Endpoint: GET /api/info" in user_text
    assert "Response excerpt:" in user_text
    assert expected_advice in user_text
    assert PASSWORD not in user_text


async def test_invalid_json_response_has_endpoint_excerpt_and_project() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=f'{{"broken": "{PASSWORD}"'.encode(),
            headers={"content-type": "application/json"},
        )

    async with make_client(handler, username="opencode", password=PASSWORD) as client:
        with pytest.raises(OpenCodeProtocolError) as exc_info:
            await client.get_server_info()

    error = exc_info.value
    assert error.project_id == "blender"
    assert error.method == "GET"
    assert error.path == "/api/info"
    assert error.response_excerpt is not None
    assert PASSWORD not in error.response_excerpt
    assert "Malformed JSON response for GET /api/info" in str(error)
    assert "GET /api/info" in str(error)
    assert PASSWORD not in str(error)

    user_text = format_error_for_user("Request failed", error, project_id="blender")
    assert "could not be parsed or validated" in user_text
    assert "Endpoint: GET /api/info" in user_text
    assert "Response excerpt:" in user_text
    assert "OpenCode 2.6.7" in user_text
    assert PASSWORD not in user_text


async def test_validation_error_preserves_locations_expected_and_actual_types() -> None:
    payload = {
        "pid": 1,
        "hostname": "host",
        "urls": ["http://opencode.test"],
        "paths": {"tmp": "/tmp"},
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeProtocolError) as exc_info:
            await client.get_server_info()

    message = str(exc_info.value)
    assert "Malformed server info response" in message
    assert "version" in message
    assert "error_type=missing" in message
    assert "actual_type=missing" in message
    assert "GET /api/info" in message
    assert "response excerpt" in message.lower()

    user_text = format_error_for_user("Request failed", exc_info.value, project_id="blender")
    assert "Details:" in user_text
    assert "version" in user_text
    assert "Endpoint: GET /api/info" in user_text


async def test_task_failure_notification_covers_stages_and_lifecycle(
    tmp_path: Path,
) -> None:
    fake = FakeOpenCodeClient()
    project = make_project("dotnet")
    store = make_store(str(tmp_path / "tasks.db"))
    supervisor = Supervisor(
        [project],
        store,
        client_factory=lambda _project: fake,
        reconnect_delay=0.01,
    )

    async with supervisor:
        # Session creation failure.
        fake.create_session_errors.append(
            OpenCodeConnectionError(
                "POST /api/session",
                project_id="dotnet",
                base_url="http://opencode-dotnet:4096",
                method="POST",
                path="/api/session",
                category="connection refused",
                cause_type="ConnectError",
                cause_message="connection refused",
                secrets=(PASSWORD,),
            )
        )
        failed = await supervisor.submit_task("dotnet", 101, "Do the work")
        first = await supervisor.wait_for_task(failed.id, timeout=2.0)
        assert first.status is TaskStatus.FAILED
        assert first.failure_stage == "session_creation"
        assert first.session_id is None
        assert "Session creation failed" in (first.error or "")
        assert "connection refused" in (first.error or "")
        assert "POST /api/session" in (first.error or "")
        assert "not retried" in (first.error or "")

        # Prompt submission failure after session creation.
        fake.prompt_errors.append(
            OpenCodeTimeoutError(
                "POST /api/session/ses_fake_1/prompt",
                project_id="dotnet",
                base_url="http://opencode-dotnet:4096",
                method="POST",
                path="/api/session/ses_fake_1/prompt",
                category="read timeout",
                timeout_seconds=2.5,
                cause_type="ReadTimeout",
                cause_message="timed out",
            )
        )
        prompt_failed = await supervisor.submit_task("dotnet", 101, "Prompt task")
        second = await supervisor.wait_for_task(prompt_failed.id, timeout=2.0)
        assert second.status is TaskStatus.FAILED
        assert second.failure_stage == "prompt_submission"
        assert second.session_id == "ses_fake_1"
        assert "Prompt submission failed" in (second.error or "")
        assert "timed out after 2.5s" in (second.error or "")

        # OpenCode execution failure keeps structured error exact.
        execution_task = await supervisor.submit_task("dotnet", 101, "Execution task")
        await wait_until(lambda: len(fake.prompt_calls) == 2)
        session_id = fake.prompt_calls[1][0]
        fake.fail_session(session_id, error_message="exploded")
        third = await supervisor.wait_for_task(execution_task.id, timeout=2.0)
        assert third.status is TaskStatus.FAILED
        assert third.failure_stage == "execution"
        assert third.error == "mock_failure: exploded"


async def test_session_and_history_retrieval_failures_are_distinct_and_escaped(
    tmp_path: Path,
) -> None:
    blender = FakeOpenCodeClient(name="blender")
    blender.sessions["ses_target"] = FakeSession(
        id="ses_target",
        title="Target <session>",
        messages=[],
    )
    blender.get_messages_always_error = OpenCodeConnectionError(
        "GET /api/session/ses_target/message",
        project_id="blender",
        base_url="http://opencode-blender:4096",
        method="GET",
        path="/api/session/ses_target/message",
        category="connection refused",
        cause_message="connection refused",
    )
    supervisor, _store = make_supervisor(tmp_path, {"blender": blender})
    service = make_service(supervisor)

    async with supervisor:
        history_reply = await service.handle_message(101, "/history blender ses_target 10")
        validate_telegram_html(history_reply)
        assert "Could not retrieve history for session 'ses_target'" in history_reply
        assert "Session not found" not in history_reply
        assert "No messages found" not in history_reply
        assert "Project: blender" in history_reply
        assert "Session: ses_target" in history_reply
        assert "Endpoint: GET /api/session/ses_target/message" in history_reply
        assert "connection refused" in history_reply

        session_reply = await service.handle_message(101, "/session blender ses_target")
        validate_telegram_html(session_reply)
        assert "Session: ses_target" in session_reply
        assert "Title: Target &lt;session&gt;" in session_reply
        assert "Summary unavailable: could not retrieve session messages" in session_reply
        assert "Could not retrieve session messages" not in session_reply
        assert "connection refused" in session_reply


async def test_failure_logs_and_telegram_outputs_redact_configured_secrets(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenCodeClient()
    fake.create_session_errors.append(
        OpenCodeConnectionError(
            "POST /api/session",
            project_id="blender",
            base_url="http://opencode.test:4096",
            method="POST",
            path="/api/session",
            category="connection refused",
            cause_message=(
                f"failed with {PASSWORD} at "
                "http://user:urlpass@opencode.test:4096/?token=querysecret"
            ),
        )
    )
    project = make_project(
        "blender",
        username="opencode",
        password=PASSWORD,
    )
    store = make_store(str(tmp_path / "tasks.db"))
    supervisor = Supervisor(
        [project],
        store,
        client_factory=lambda _project: fake,
        reconnect_delay=0.01,
    )
    with caplog.at_level(logging.INFO):
        async with supervisor:
            task = await supervisor.submit_task("blender", 101, "Secret test <task>")
            failed = await supervisor.wait_for_task(task.id, timeout=2.0)
            notification = format_task_notification(failed)

    assert failed.status is TaskStatus.FAILED
    assert PASSWORD not in (failed.error or "")
    assert "urlpass" not in (failed.error or "")
    assert "querysecret" not in (failed.error or "")
    assert PASSWORD not in notification
    assert PASSWORD not in caplog.text
    assert "urlpass" not in caplog.text
    assert "querysecret" not in caplog.text
    assert "connection refused" in (failed.error or "")
    assert "Task description: Secret test &lt;task&gt;" in notification
    validate_telegram_html(notification)


async def test_one_project_failure_does_not_affect_another_queue(tmp_path: Path) -> None:
    blender = FakeOpenCodeClient(name="blender")
    dotnet = FakeOpenCodeClient(name="dotnet")
    blender.create_session_errors.append(
        OpenCodeConnectionError(
            "POST /api/session",
            project_id="blender",
            base_url="http://opencode-blender:4096",
            method="POST",
            path="/api/session",
            category="connection refused",
            cause_message="connection refused",
        )
    )
    store = make_store(str(tmp_path / "tasks.db"))
    supervisor = Supervisor(
        [make_project("blender"), make_project("dotnet")],
        store,
        client_factory=lambda project: blender if project.id == "blender" else dotnet,
        reconnect_delay=0.01,
    )

    async with supervisor:
        blender_task = await supervisor.submit_task("blender", 101, "blender work")
        dotnet_task = await supervisor.submit_task("dotnet", 101, "dotnet work")
        blender_done = await supervisor.wait_for_task(blender_task.id, timeout=2.0)
        assert blender_done.status is TaskStatus.FAILED
        assert blender_done.failure_stage == "session_creation"

        await wait_until(lambda: len(dotnet.prompt_calls) == 1)
        dotnet.complete_success(dotnet.prompt_calls[0][0], "dotnet completed")
        dotnet_done = await supervisor.wait_for_task(dotnet_task.id, timeout=2.0)
        assert dotnet_done.status is TaskStatus.SUCCEEDED
        assert dotnet_done.result == "dotnet completed"
        assert dotnet.create_session_calls == ["Supervisor task " + dotnet_task.id]


class FakeBot:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.sent: list[dict[str, object]] = []

    async def send_message(self, **kwargs: object) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)


class FakeChat:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.id = 456
        self.sent: list[str] = []

    async def send_message(self, text: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(text)


class FakeUser:
    id = 123


class FakeMessage:
    text = "/sessions blender"


class FakeUpdate:
    update_id = 789
    effective_user = FakeUser()
    effective_message = FakeMessage()

    def __init__(self, chat: FakeChat) -> None:
        self.effective_chat = chat


class FakeContext:
    def __init__(self, error: BaseException, bot: FakeBot) -> None:
        self.error = error
        self.bot = bot


def succeeded_task() -> Task:
    task = Task.create(
        task_id="task-notify",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Send report",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_notify")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(
        TaskStatus.SUCCEEDED,
        outcome="succeeded",
        result="Completed work",
    )
    return task


async def test_notification_delivery_failure_is_logged_without_changing_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    task = succeeded_task()
    app = type("FakeApplication", (), {"bot": FakeBot(BadRequest("Can't parse entities"))})()
    with caplog.at_level(logging.ERROR):
        await send_task_notification(app, task, secrets=(TOKEN,))

    assert task.status is TaskStatus.SUCCEEDED
    assert "telegram.notification.failed" in caplog.text
    assert "task=task-notify" in caplog.text
    assert "project=blender" in caplog.text
    assert "session=ses_notify" in caplog.text
    assert "BadRequest" in caplog.text
    assert "Can't parse entities" in caplog.text
    assert TOKEN not in caplog.text


async def test_global_telegram_error_handler_logs_traceback_and_replies_safely(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = FakeChat()
    update = FakeUpdate(chat)
    context = FakeContext(
        RuntimeError(f"handler boom with {TOKEN}"),
        FakeBot(),
    )

    with caplog.at_level(logging.ERROR):
        await handle_application_error(
            update,
            context,
            secrets=(TOKEN,),
        )

    assert "telegram.handler.unexpected" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "update_id=789" in caplog.text
    assert "user_id=123" in caplog.text
    assert "chat_id=456" in caplog.text
    assert "command=sessions" in caplog.text
    assert "RuntimeError" in caplog.text
    assert TOKEN not in caplog.text
    assert len(chat.sent) == 1
    assert "unexpected error" in chat.sent[0]
    assert "boom" not in chat.sent[0]


async def test_global_error_handler_handles_bad_request_and_send_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = FakeChat()
    update = FakeUpdate(chat)
    context = FakeContext(
        BadRequest("Can't parse entities: unsupported start tag"),
        FakeBot(),
    )
    with caplog.at_level(logging.ERROR):
        await handle_application_error(update, context)
    assert "telegram.handler.telegram_error" in caplog.text
    assert "Can't parse entities" in caplog.text
    assert len(chat.sent) == 1
    assert "could not render" in chat.sent[0]

    failing_chat = FakeChat(RuntimeError("send failed"))
    failing_update = FakeUpdate(failing_chat)
    failing_context = FakeContext(RuntimeError("original failure"), FakeBot())
    with caplog.at_level(logging.WARNING):
        await handle_application_error(failing_update, failing_context)
    assert "telegram.error_reply.failed" in caplog.text
    assert "send failed" in caplog.text
