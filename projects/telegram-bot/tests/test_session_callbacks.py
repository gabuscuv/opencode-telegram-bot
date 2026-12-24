from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telegram import InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import CommandService
from telegram_supervisor.config import Settings
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.session_monitor import (
    SessionEventKind,
    SessionEventNotification,
    SessionOrigin,
)
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_bot import (
    build_application,
    handle_callback_query,
    send_session_event_notification,
)
from telegram_supervisor.telegram_callbacks import (
    CALLBACK_DATA_LIMIT,
    CallbackDataError,
    SessionCallbackCodec,
    build_session_keyboard,
)
from telegram_supervisor.telegram_formatting import validate_telegram_html
from tests.support import FakeOpenCodeClient, FakeSession, make_project, make_store


def make_supervisor(tmp_path: Path, fake: FakeOpenCodeClient) -> tuple[Supervisor, TaskStore]:
    store = make_store(str(tmp_path / "tasks.db"))
    return (
        Supervisor(
            [make_project("blender"), make_project("dotnet")],
            store,
            client_factory=lambda project: fake,
            reconnect_delay=0.01,
        ),
        store,
    )


def make_session_fake() -> FakeOpenCodeClient:
    fake = FakeOpenCodeClient(name="blender")
    fake.sessions["ses_1"] = FakeSession(
        id="ses_1",
        title="Inspectable session",
        outcome="succeeded",
        messages=[
            {"id": "msg_1", "time": {"created": 1.0}, "type": "user", "text": "hello"},
            {
                "id": "msg_2",
                "time": {"created": 2.0},
                "type": "assistant",
                "agent": "build",
                "model": {"id": "model", "providerID": "provider"},
                "content": [{"type": "text", "text": "Final answer"}],
            },
        ],
    )
    return fake


def make_service(supervisor: Supervisor, allowed: list[int] | None = None) -> CommandService:
    return CommandService(
        supervisor,
        TelegramAuthorization(allowed or [101]),
    )


def test_callback_codec_direct_and_token_encoding_respects_64_byte_limit() -> None:
    codec = SessionCallbackCodec()
    direct = codec.encode("inspect", "blender", "ses_abc")
    assert direct.startswith("s1:inspect:blender:ses_abc")
    assert len(direct.encode("utf-8")) <= CALLBACK_DATA_LIMIT
    target = codec.decode(direct)
    assert target.action == "inspect"
    assert target.project_id == "blender"
    assert target.session_id == "ses_abc"

    history = codec.encode("history", "blender", "ses_abc")
    decoded_history = codec.decode(history)
    assert decoded_history.action == "history"

    long_project = "p" * 64
    long_session = "ses_" + "x" * 80
    token_data = codec.encode("inspect", long_project, long_session)
    assert token_data.startswith("sT:")
    assert len(token_data.encode("utf-8")) <= CALLBACK_DATA_LIMIT
    token_target = codec.decode(token_data)
    assert token_target.project_id == long_project
    assert token_target.session_id == long_session

    # Non-ASCII identifiers also avoid direct embedding and stay bounded.
    unicode_data = codec.encode("history", "blender", "ses_é" + "x" * 40)
    assert len(unicode_data.encode("utf-8")) <= CALLBACK_DATA_LIMIT
    assert codec.decode(unicode_data).session_id == "ses_é" + "x" * 40

    for invalid in (
        None,
        "",
        "bogus",
        "s1:inspect:blender",
        "s1:unknown:blender:ses_1",
        "s1:inspect::ses_1",
        "s1:inspect:blender:",
        "sT:missing",
        "x" * 65,
    ):
        with pytest.raises(CallbackDataError):
            codec.decode(invalid)


def test_session_keyboard_buttons_and_callback_data() -> None:
    codec = SessionCallbackCodec()
    keyboard = build_session_keyboard("blender", "ses_1", codec)
    assert isinstance(keyboard, InlineKeyboardMarkup)
    assert len(keyboard.inline_keyboard) == 1
    buttons = keyboard.inline_keyboard[0]
    assert [button.text for button in buttons] == ["Inspect session", "Recent history"]
    for button in buttons:
        assert button.callback_data is not None
        assert len(button.callback_data.encode("utf-8")) <= CALLBACK_DATA_LIMIT
        target = codec.decode(button.callback_data)
        assert target.project_id == "blender"
        assert target.session_id == "ses_1"
    assert codec.decode(buttons[0].callback_data or "").action == "inspect"
    assert codec.decode(buttons[1].callback_data or "").action == "history"


async def test_callback_inspect_and_history_reuse_command_results(tmp_path: Path) -> None:
    fake = make_session_fake()
    supervisor, _store = make_supervisor(tmp_path, fake)
    service = make_service(supervisor)

    async with supervisor:
        inspect_data = service.callback_codec.encode("inspect", "blender", "ses_1")
        history_data = service.callback_codec.encode("history", "blender", "ses_1")

        inspect_reply = await service.handle_callback(101, inspect_data)
        expected_inspect = await service.handle_message(101, "/session blender ses_1")
        assert inspect_reply == expected_inspect
        validate_telegram_html(inspect_reply)
        assert "Session: ses_1" in inspect_reply
        assert "Final answer" in inspect_reply

        history_reply = await service.handle_callback(101, history_data)
        expected_history = await service.handle_message(101, "/history blender ses_1")
        assert history_reply == expected_history
        validate_telegram_html(history_reply)
        assert "Final answer" in history_reply
        assert "Showing the latest 2 message(s)" in history_reply


async def test_callback_authorization_project_and_session_validation(tmp_path: Path) -> None:
    fake = make_session_fake()
    supervisor, _store = make_supervisor(tmp_path, fake)
    service = make_service(supervisor, allowed=[101])

    async with supervisor:
        await supervisor.start()
        inspect_data = service.callback_codec.encode("inspect", "blender", "ses_1")
        calls_before = (
            len(fake.get_session_calls),
            len(fake.get_messages_calls),
        )
        unauthorized = await service.handle_callback(999, inspect_data)
        assert unauthorized.startswith("Unauthorized")
        assert calls_before == (
            len(fake.get_session_calls),
            len(fake.get_messages_calls),
        )

        unknown_project = service.callback_codec.encode("inspect", "missing", "ses_1")
        reply_unknown = await service.handle_callback(101, unknown_project)
        validate_telegram_html(reply_unknown)
        assert "Unknown project 'missing'" in reply_unknown

        invalid_session = service.callback_codec.encode("inspect", "blender", "bad")
        reply_invalid = await service.handle_callback(101, invalid_session)
        validate_telegram_html(reply_invalid)
        assert "Invalid session ID" in reply_invalid

        missing_session = service.callback_codec.encode("inspect", "blender", "ses_missing")
        reply_missing = await service.handle_callback(101, missing_session)
        validate_telegram_html(reply_missing)
        assert "Session not found" in reply_missing

        invalid_callback = await service.handle_callback(101, "s1:inspect:blender")
        validate_telegram_html(invalid_callback)
        assert "Invalid or expired session action" in invalid_callback


class FakeCallbackQuery:
    def __init__(
        self,
        *,
        data: str | None,
        user_id: int | None,
        chat_id: int | None = 101,
    ) -> None:
        self.data = data
        self.from_user = SimpleUser(user_id) if user_id is not None else None
        self.message = SimpleMessage(chat_id) if chat_id is not None else None
        self.answer_calls = 0

    async def answer(self) -> None:
        self.answer_calls += 1


class SimpleUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class SimpleMessage:
    def __init__(self, chat_id: int) -> None:
        self.chat_id = chat_id


class FakeUpdate:
    def __init__(self, query: FakeCallbackQuery) -> None:
        self.callback_query = query


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)


class FakeContext:
    def __init__(self) -> None:
        self.bot = FakeBot()


async def test_callback_query_handler_answers_and_sends_session_reply(
    tmp_path: Path,
) -> None:
    fake = make_session_fake()
    supervisor, _store = make_supervisor(tmp_path, fake)
    service = make_service(supervisor)

    async with supervisor:
        query = FakeCallbackQuery(
            data=service.callback_codec.encode("inspect", "blender", "ses_1"),
            user_id=101,
        )
        context = FakeContext()
        await handle_callback_query(
            FakeUpdate(query),
            context,
            command_service=service,
        )
        assert query.answer_calls == 1
        assert len(context.bot.sent) == 1
        sent = context.bot.sent[0]
        assert sent["chat_id"] == 101
        assert "Session: ses_1" in sent["text"]
        validate_telegram_html(sent["text"])

        # Deleted/missing session is answered and reported gracefully.
        missing_query = FakeCallbackQuery(
            data=service.callback_codec.encode("inspect", "blender", "ses_missing"),
            user_id=101,
        )
        missing_context = FakeContext()
        await handle_callback_query(
            FakeUpdate(missing_query),
            missing_context,
            command_service=service,
        )
        assert missing_query.answer_calls == 1
        assert "Session not found" in missing_context.bot.sent[0]["text"]

        # Invalid data and unauthorized users still acknowledge the query.
        invalid_query = FakeCallbackQuery(data="bogus", user_id=101)
        invalid_context = FakeContext()
        await handle_callback_query(
            FakeUpdate(invalid_query),
            invalid_context,
            command_service=service,
        )
        assert invalid_query.answer_calls == 1
        assert "Invalid or expired" in invalid_context.bot.sent[0]["text"]

        unauth_query = FakeCallbackQuery(
            data=service.callback_codec.encode("inspect", "blender", "ses_1"),
            user_id=999,
        )
        unauth_context = FakeContext()
        await handle_callback_query(
            FakeUpdate(unauth_query),
            unauth_context,
            command_service=service,
        )
        assert unauth_query.answer_calls == 1
        assert unauth_context.bot.sent[0]["text"].startswith("Unauthorized")


async def test_proactive_notification_attaches_inspect_and_history_buttons() -> None:
    class CaptureBot:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_message(self, **kwargs: Any) -> None:
            self.sent.append(kwargs)

    app = type("FakeApplication", (), {"bot": CaptureBot()})()
    codec = SessionCallbackCodec()
    notification = SessionEventNotification(
        kind=SessionEventKind.EXECUTION_STARTED,
        project_id="blender",
        session_id="ses_1",
        session_title="TUI title",
        timestamp=1.0,
        origin=SessionOrigin.EXTERNAL_UNKNOWN,
    )
    await send_session_event_notification(
        app,
        notification,
        [101],
        callback_codec=codec,
    )
    assert len(app.bot.sent) == 1
    sent = app.bot.sent[0]
    assert "OpenCode execution started" in sent["text"]
    keyboard = sent["reply_markup"]
    assert isinstance(keyboard, InlineKeyboardMarkup)
    labels = [button.text for button in keyboard.inline_keyboard[0]]
    assert labels == ["Inspect session", "Recent history"]
    inspect_data = keyboard.inline_keyboard[0][0].callback_data
    assert inspect_data is not None
    target = codec.decode(inspect_data)
    assert target.action == "inspect"
    assert target.project_id == "blender"
    assert target.session_id == "ses_1"
    assert len(inspect_data.encode("utf-8")) <= CALLBACK_DATA_LIMIT
    validate_telegram_html(sent["text"])


def test_build_application_registers_callback_query_handler(tmp_path: Path) -> None:
    project = make_project("blender")
    settings = Settings(
        telegram_bot_token="123456:TEST-token",
        telegram_authorized_user_ids=[101],
        opencode_projects=[project],
        supervisor_proactive_session_notifications=False,
    )
    store = make_store(str(tmp_path / "tasks.db"))
    supervisor = Supervisor(
        [project],
        store,
        client_factory=lambda _project: FakeOpenCodeClient(),
        reconnect_delay=0.01,
    )
    try:
        application = build_application(settings, supervisor)
        assert any(
            isinstance(handler, CallbackQueryHandler)
            for group_handlers in application.handlers.values()
            for handler in group_handlers
        )
    finally:
        store.close()
