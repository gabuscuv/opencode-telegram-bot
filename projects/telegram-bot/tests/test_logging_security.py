from __future__ import annotations

import logging
from typing import Any

import httpx
from telegram.error import BadRequest

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.diagnostics import (
    RedactingLogFilter,
    install_log_redaction,
    redact_url,
    sanitize_diagnostic_text,
)
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_client import HttpOpenCodeClient
from telegram_supervisor.telegram_bot import send_task_notification

TOKEN = "123456789:AAHsecretTelegramTokenValue_xyz"
PASSWORD = "opencode-secret-password"


def test_redact_url_hides_telegram_bot_token_and_credentials() -> None:
    get_me = f"https://api.telegram.org/bot{TOKEN}/getMe"
    assert redact_url(get_me) == "https://api.telegram.org/bot***/getMe"
    file_url = f"https://api.telegram.org/file/bot{TOKEN}/photos/file.jpg"
    assert redact_url(file_url) == "https://api.telegram.org/file/bot***/photos/file.jpg"
    assert TOKEN not in redact_url(file_url)

    with_credentials = "https://user:pass@api.telegram.org:443/path?token=abc&limit=5"
    redacted = redact_url(with_credentials)
    assert redacted == "https://api.telegram.org:443/path?token=***&limit=5"
    assert "user" not in redacted and "pass" not in redacted and "abc" not in redacted


def test_sanitize_diagnostic_text_redacts_token_in_urls_and_messages() -> None:
    text = (
        f"HTTP Request: POST https://api.telegram.org/bot{TOKEN}/sendMessage failed; "
        f"retry https://api.telegram.org/bot999999:UNKNOWNTOKEN123456/getUpdates; "
        f"password={PASSWORD} Authorization: Bearer header-secret"
    )
    sanitized = sanitize_diagnostic_text(text, secrets=(PASSWORD,))
    assert TOKEN not in sanitized
    assert "UNKNOWNTOKEN123456" not in sanitized
    assert PASSWORD not in sanitized
    assert "header-secret" not in sanitized
    assert "https://api.telegram.org/bot***/sendMessage" in sanitized
    assert "https://api.telegram.org/bot***/getUpdates" in sanitized
    assert "password=***" in sanitized
    assert "Authorization: Bearer ***" in sanitized


def test_httpx_telegram_operation_logs_are_sanitized_before_emission(
    caplog: Any,
) -> None:
    install_log_redaction((TOKEN,))
    httpx_logger = logging.getLogger("httpx")
    operations = ("getMe", "getUpdates", "sendMessage", "deleteWebhook")
    with caplog.at_level(logging.INFO, logger="httpx"):
        for operation in operations:
            httpx_logger.info(
                'HTTP Request: %s %s "%s %d %s"',
                "POST",
                f"https://api.telegram.org/bot{TOKEN}/{operation}",
                "HTTP/1.1",
                200,
                "OK",
            )
    assert TOKEN not in caplog.text
    for operation in operations:
        assert f"https://api.telegram.org/bot***/{operation}" in caplog.text
    assert "POST" in caplog.text
    assert "200" in caplog.text
    assert any(isinstance(item, RedactingLogFilter) for item in httpx_logger.filters)


def test_http_log_filter_redacts_generic_telegram_token_without_configuration(
    caplog: Any,
) -> None:
    install_log_redaction(())
    httpx_logger = logging.getLogger("httpx")
    unconfigured_token = "987654321:ZZZ_unconfigured_token-abc"
    with caplog.at_level(logging.INFO, logger="httpx"):
        httpx_logger.info(
            "HTTP Request: POST https://api.telegram.org/bot%s/getMe",
            unconfigured_token,
        )
    assert unconfigured_token not in caplog.text
    assert "https://api.telegram.org/bot***/getMe" in caplog.text


def test_http_log_filter_redacts_exception_tracebacks_and_headers(caplog: Any) -> None:
    install_log_redaction((TOKEN,))
    httpx_logger = logging.getLogger("httpx")
    with caplog.at_level(logging.ERROR, logger="httpx"):
        try:
            raise RuntimeError(
                f"POST https://api.telegram.org/bot{TOKEN}/sendMessage failed; "
                "Authorization: Bearer header-secret; token=query-secret"
            )
        except RuntimeError:
            httpx_logger.exception("HTTP request failed")
    assert TOKEN not in caplog.text
    assert "header-secret" not in caplog.text
    assert "query-secret" not in caplog.text
    assert "https://api.telegram.org/bot***/sendMessage" in caplog.text
    assert "Authorization: Bearer ***" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text


async def test_opencode_client_debug_logs_keep_context_and_duration(caplog: Any) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "version": "2.6.7",
                "pid": 1,
                "urls": [],
                "paths": {"tmp": "/tmp"},
            },
        )

    project = ProjectConfig(id="blender", base_url="http://opencode.test:4096")
    with caplog.at_level(logging.DEBUG, logger="telegram_supervisor.opencode_client"):
        async with HttpOpenCodeClient(
            project,
            transport=httpx.MockTransport(handler),
        ) as client:
            await client.get_server_info()

    assert "opencode.request project=blender instance=http://opencode.test:4096/" in caplog.text
    assert "method=GET path=/api/info" in caplog.text
    assert "opencode.response project=blender instance=http://opencode.test:4096/" in caplog.text
    assert "method=GET path=/api/info status=200 duration_ms=" in caplog.text
    assert PASSWORD not in caplog.text


async def test_notification_failure_log_redacts_token(caplog: Any) -> None:
    task = Task.create(
        task_id="task-notify",
        project_id="blender",
        requester_telegram_id=101,
        prompt="Notify",
    )
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_notify")
    task.transition_to(TaskStatus.RUNNING)
    task.transition_to(TaskStatus.SUCCEEDED, outcome="succeeded", result="done")

    class FailingBot:
        async def send_message(self, **_kwargs: object) -> None:
            raise BadRequest(f"POST https://api.telegram.org/bot{TOKEN}/sendMessage failed")

    app = type("FakeApplication", (), {"bot": FailingBot()})()
    with caplog.at_level(logging.ERROR):
        await send_task_notification(app, task, secrets=(TOKEN,))
    assert TOKEN not in caplog.text
    assert "https://api.telegram.org/bot***/sendMessage" in caplog.text
    assert task.status is TaskStatus.SUCCEEDED


def test_configure_logging_sanitizes_http_loggers_and_controls_verbosity(
    caplog: Any,
) -> None:
    from telegram_supervisor.main import configure_logging

    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    old_root_level = root.level
    old_httpx_level = httpx_logger.level
    old_httpcore_level = httpcore_logger.level
    old_handlers = list(root.handlers)
    old_filters = list(root.filters)
    try:
        configure_logging("INFO", secrets=(TOKEN,))
        assert httpx_logger.level == logging.WARNING
        assert httpcore_logger.level == logging.WARNING

        configure_logging("DEBUG", secrets=(TOKEN,))
        assert httpx_logger.level == logging.DEBUG
        assert httpcore_logger.level == logging.DEBUG
        with caplog.at_level(logging.INFO, logger="httpx"):
            httpx_logger.info(
                "HTTP Request: POST https://api.telegram.org/bot%s/getMe",
                TOKEN,
            )
        assert TOKEN not in caplog.text
        assert "https://api.telegram.org/bot***/getMe" in caplog.text
        assert any(isinstance(item, RedactingLogFilter) for item in httpcore_logger.filters)
    finally:
        root.handlers[:] = old_handlers
        root.filters[:] = old_filters
        root.setLevel(old_root_level)
        httpx_logger.setLevel(old_httpx_level)
        httpcore_logger.setLevel(old_httpcore_level)
