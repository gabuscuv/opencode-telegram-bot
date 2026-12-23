"""Thin python-telegram-bot wiring for supervisor commands and notifications."""

from __future__ import annotations

import logging
from typing import Any

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import (
    COMMANDS,
    CommandParseError,
    CommandService,
    format_task_notification,
    parse_command,
)
from telegram_supervisor.config import Settings
from telegram_supervisor.models import Task
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_formatting import split_telegram_messages

logger = logging.getLogger(__name__)

TELEGRAM_PARSE_MODE = "HTML"


async def _reply_in_chunks(
    message: Any,
    text: str,
) -> None:
    for chunk in split_telegram_messages(text):
        if chunk:
            await message.reply_text(chunk, parse_mode=TELEGRAM_PARSE_MODE)


def build_application(settings: Settings, supervisor: Supervisor) -> Application:
    """Build a Telegram application with command handlers and lifecycle hooks.

    This does not start polling or make network requests. Callers are expected
    to run the returned application or test handler registration directly.
    """

    authorization = TelegramAuthorization.from_settings(settings)
    command_service = CommandService(supervisor, authorization)

    async def post_init(application_instance: Any) -> None:
        async def notify_task_change(task: Task) -> None:
            if not task.is_terminal:
                return
            try:
                for chunk in split_telegram_messages(format_task_notification(task)):
                    if chunk:
                        await application_instance.bot.send_message(
                            chat_id=task.requester_telegram_id,
                            text=chunk,
                            parse_mode=TELEGRAM_PARSE_MODE,
                        )
            except Exception:
                logger.exception(
                    "Failed to send Telegram notification for task %s",
                    task.id,
                )

        supervisor.set_task_change_callback(notify_task_change)
        await supervisor.start()

    async def post_shutdown(_application: Any) -> None:
        await supervisor.shutdown()

    async def handle_command(
        update: Update,
        _context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        user = update.effective_user
        user_id = user.id if user is not None else None
        reply = await command_service.handle_message(
            user_id=user_id,
            text=message.text,
        )
        await _reply_in_chunks(message, reply)

    async def handle_unknown_command(
        update: Update,
        _context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        try:
            parsed = parse_command(message.text)
        except CommandParseError:
            parsed = None
        if parsed is not None and parsed.name in COMMANDS:
            return
        user = update.effective_user
        user_id = user.id if user is not None else None
        reply = await command_service.handle_message(
            user_id=user_id,
            text=message.text,
        )
        await _reply_in_chunks(message, reply)

    application = (
        Application.builder()
        .token(settings.telegram_bot_token.get_secret_value())
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    for command in COMMANDS:
        application.add_handler(CommandHandler(command, handle_command))
    application.add_handler(
        MessageHandler(filters.COMMAND, handle_unknown_command),
        group=1,
    )

    return application


def run_bot(settings: Settings, supervisor: Supervisor) -> None:
    """Build the application and run blocking Telegram polling."""

    application = build_application(settings, supervisor)
    application.run_polling()
