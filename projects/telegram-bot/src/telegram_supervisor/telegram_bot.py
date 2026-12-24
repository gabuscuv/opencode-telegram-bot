"""Thin python-telegram-bot wiring for supervisor commands and notifications."""

from __future__ import annotations

import logging
import traceback
from typing import Any

from telegram import Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
    format_session_event_notification,
    format_task_notification,
    parse_command,
)
from telegram_supervisor.config import Settings
from telegram_supervisor.diagnostics import (
    format_exception_summary,
    sanitize_diagnostic_text,
)
from telegram_supervisor.models import Task
from telegram_supervisor.notification_state import NotificationStateStore
from telegram_supervisor.session_monitor import (
    SessionEventMonitor,
    SessionEventNotification,
)
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_callbacks import (
    SessionCallbackCodec,
    build_session_keyboard,
)
from telegram_supervisor.telegram_formatting import render_telegram_chunks

logger = logging.getLogger(__name__)

TELEGRAM_PARSE_MODE = "HTML"


async def _reply_in_chunks(
    message: Any,
    text: str,
) -> None:
    for chunk in render_telegram_chunks(text):
        if chunk:
            await message.reply_text(chunk, parse_mode=TELEGRAM_PARSE_MODE)


def _update_context_for_logs(update: object) -> str:
    update_id = getattr(update, "update_id", None)
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    message = getattr(update, "effective_message", None)
    text = getattr(message, "text", None)
    command_name = "none"
    if isinstance(text, str) and text.startswith("/"):
        try:
            command_name = parse_command(text).name
        except CommandParseError:
            command_name = "invalid"
    return (
        f"update_id={update_id if update_id is not None else 'unknown'} "
        f"user_id={user_id if user_id is not None else 'unknown'} "
        f"chat_id={chat_id if chat_id is not None else 'unknown'} "
        f"command={command_name}"
    )


def _friendly_error_reply(exc: BaseException | None) -> str:
    if isinstance(exc, BadRequest) and "parse entities" in str(exc).casefold():
        return (
            "⚠️ The Supervisor could not render that response for Telegram because "
            "its formatting was invalid. The error has been logged. Please try again "
            "or use /help."
        )
    if isinstance(exc, TelegramError):
        return (
            "⚠️ Telegram could not deliver that response. The error has been logged. "
            "Please try again or use /help."
        )
    return (
        "⚠️ The Supervisor encountered an unexpected error while processing your "
        "request. The error has been logged. Please try again or use /help."
    )


async def _send_friendly_error(
    update: object,
    context: Any,
    exc: BaseException | None,
    *,
    secrets: tuple[str, ...],
) -> None:
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        user = getattr(update, "effective_user", None)
        chat_id = getattr(user, "id", None)
    if chat_id is None:
        chat_id = getattr(context, "chat_id", None)
    if chat_id is None:
        return
    reply_text = _friendly_error_reply(exc)
    try:
        if chat is not None and hasattr(chat, "send_message"):
            await chat.send_message(reply_text)
        else:
            await context.bot.send_message(chat_id=chat_id, text=reply_text)
    except Exception as send_exc:
        logger.warning(
            "telegram.error_reply.failed chat_id=%s error=%s",
            chat_id,
            sanitize_diagnostic_text(
                format_exception_summary(send_exc, secrets=secrets),
                secrets=secrets,
                max_length=800,
            ),
        )


async def handle_application_error(
    update: object,
    context: Any,
    *,
    secrets: tuple[str, ...] = (),
) -> None:
    """Application-level Telegram error handler: log safely and keep polling."""

    exc = getattr(context, "error", None)
    context_text = _update_context_for_logs(update)
    safe_error = (
        sanitize_diagnostic_text(
            format_exception_summary(exc, secrets=secrets),
            secrets=secrets,
            max_length=1000,
        )
        if isinstance(exc, BaseException)
        else "no exception attached"
    )

    if isinstance(exc, TelegramError):
        logger.error("telegram.handler.telegram_error %s error=%s", context_text, safe_error)
    elif isinstance(exc, BaseException):
        if exc.__traceback__ is not None:
            formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        else:
            formatted = (
                "Traceback (most recent call last):\n"
                "  <no traceback attached to context.error>\n"
                + "".join(traceback.format_exception_only(type(exc), exc))
            )
        safe_traceback = sanitize_diagnostic_text(
            formatted,
            secrets=secrets,
            max_length=4000,
        )
        logger.error(
            "telegram.handler.unexpected %s error=%s\n%s",
            context_text,
            safe_error,
            safe_traceback,
        )
    else:
        logger.error("telegram.handler.error %s %s", context_text, safe_error)

    await _send_friendly_error(update, context, exc, secrets=secrets)


async def send_task_notification(
    application_instance: Any,
    task: Task,
    *,
    secrets: tuple[str, ...] = (),
) -> None:
    """Send one terminal task notification without changing task state."""

    try:
        chunks = render_telegram_chunks(format_task_notification(task))
        for chunk in chunks:
            if chunk:
                await application_instance.bot.send_message(
                    chat_id=task.requester_telegram_id,
                    text=chunk,
                    parse_mode=TELEGRAM_PARSE_MODE,
                )
    except Exception as exc:
        logger.error(
            "telegram.notification.failed project=%s task=%s session=%s chat_id=%s error=%s",
            task.project_id,
            task.id,
            task.session_id or "none",
            task.requester_telegram_id,
            sanitize_diagnostic_text(
                format_exception_summary(exc, secrets=secrets),
                secrets=secrets,
                max_length=1000,
            ),
        )


async def send_session_event_notification(
    application_instance: Any,
    notification: SessionEventNotification,
    user_ids: tuple[int, ...] | list[int] | frozenset[int],
    *,
    secrets: tuple[str, ...] = (),
    callback_codec: SessionCallbackCodec | None = None,
) -> None:
    """Broadcast one proactive session notification to authorized Telegram users."""

    codec = callback_codec or SessionCallbackCodec()
    try:
        chunks = render_telegram_chunks(format_session_event_notification(notification))
        keyboard = build_session_keyboard(
            notification.project_id,
            notification.session_id,
            codec,
        )
    except Exception as exc:
        logger.error(
            "telegram.session_notification.render_failed project=%s session=%s kind=%s error=%s",
            notification.project_id,
            notification.session_id,
            notification.kind.value,
            sanitize_diagnostic_text(
                format_exception_summary(exc, secrets=secrets),
                secrets=secrets,
                max_length=1000,
            ),
        )
        return
    for user_id in sorted(set(user_ids)):
        try:
            for chunk in chunks:
                if chunk:
                    await application_instance.bot.send_message(
                        chat_id=user_id,
                        text=chunk,
                        parse_mode=TELEGRAM_PARSE_MODE,
                        reply_markup=keyboard,
                    )
        except Exception as exc:
            logger.error(
                "telegram.session_notification.failed project=%s session=%s "
                "kind=%s chat_id=%s error=%s",
                notification.project_id,
                notification.session_id,
                notification.kind.value,
                user_id,
                sanitize_diagnostic_text(
                    format_exception_summary(exc, secrets=secrets),
                    secrets=secrets,
                    max_length=1000,
                ),
            )


async def handle_callback_query(
    update: object,
    context: Any,
    *,
    command_service: CommandService,
    secrets: tuple[str, ...] = (),
) -> None:
    """Answer an inline callback query and execute its existing session action."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    try:
        await query.answer()
    except Exception as exc:
        logger.warning(
            "telegram.callback.answer_failed error=%s",
            sanitize_diagnostic_text(
                format_exception_summary(exc, secrets=secrets),
                secrets=secrets,
                max_length=800,
            ),
        )
    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    try:
        reply = await command_service.handle_callback(
            user_id,
            getattr(query, "data", None),
        )
    except Exception as exc:
        logger.error(
            "telegram.callback.failed user_id=%s error=%s",
            user_id,
            sanitize_diagnostic_text(
                format_exception_summary(exc, secrets=secrets),
                secrets=secrets,
                max_length=1000,
            ),
        )
        reply = (
            "⚠️ The Supervisor could not process that session action. "
            "The error has been logged. Please try /sessions or /help."
        )
    if not reply:
        return
    message = getattr(query, "message", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = user_id
    if chat_id is None:
        return
    try:
        for chunk in render_telegram_chunks(reply):
            if chunk:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=TELEGRAM_PARSE_MODE,
                )
    except Exception as exc:
        logger.error(
            "telegram.callback.reply_failed user_id=%s chat_id=%s error=%s",
            user_id,
            chat_id,
            sanitize_diagnostic_text(
                format_exception_summary(exc, secrets=secrets),
                secrets=secrets,
                max_length=1000,
            ),
        )


def build_application(
    settings: Settings,
    supervisor: Supervisor,
    *,
    monitor: SessionEventMonitor | None = None,
) -> Application:
    """Build a Telegram application with handlers, notifications, and session monitor.

    This does not start polling, monitoring, or network requests. Callers are
    expected to run the returned application or test handler registration
    directly.
    """

    authorization = TelegramAuthorization.from_settings(settings)
    command_service = CommandService(supervisor, authorization)
    bot_token = settings.telegram_bot_token.get_secret_value()
    if monitor is None and settings.proactive_session_notifications:
        monitor = SessionEventMonitor(
            settings.opencode_projects,
            state_store=NotificationStateStore(settings.database_path),
            task_lookup=supervisor.get_task_by_session,
            include_completion_summary=settings.notification_include_summary,
            summary_max_chars=settings.notification_summary_max_chars,
        )

    async def post_init(application_instance: Any) -> None:
        async def notify_task_change(task: Task) -> None:
            if not task.is_terminal:
                return
            await send_task_notification(
                application_instance,
                task,
                secrets=(bot_token,),
            )

        supervisor.set_task_change_callback(notify_task_change)
        await supervisor.start()
        if monitor is not None:
            monitor.set_task_lookup(supervisor.get_task_by_session)

            async def notify_session_event(
                notification: SessionEventNotification,
            ) -> None:
                await send_session_event_notification(
                    application_instance,
                    notification,
                    settings.telegram_authorized_user_ids,
                    secrets=(bot_token,),
                    callback_codec=command_service.callback_codec,
                )

            monitor.set_notification_callback(notify_session_event)
            await monitor.start()

    async def post_shutdown(_application: Any) -> None:
        if monitor is not None:
            await monitor.stop()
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

    async def handle_error(
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        await handle_application_error(update, context, secrets=(bot_token,))

    async def handle_callback(
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        await handle_callback_query(
            update,
            context,
            command_service=command_service,
            secrets=(bot_token,),
        )

    application = (
        Application.builder()
        .token(bot_token)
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
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_error_handler(handle_error)

    return application


def run_bot(settings: Settings, supervisor: Supervisor) -> None:
    """Build the application and run blocking Telegram polling."""

    application = build_application(settings, supervisor)
    application.run_polling()
