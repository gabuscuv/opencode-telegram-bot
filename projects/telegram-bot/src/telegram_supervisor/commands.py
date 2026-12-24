"""Telegram command parsing and service logic independent of Telegram networking."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.diagnostics import (
    format_error_for_user,
    format_failure_advice,
    sanitize_diagnostic_text,
)
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.opencode_models import SessionInfo
from telegram_supervisor.persistence import TaskStoreError
from telegram_supervisor.session_history import (
    format_latest_message_summary,
    format_session_message,
    format_session_summary,
    format_timestamp,
    truncate_text,
)
from telegram_supervisor.session_monitor import (
    SessionEventKind,
    SessionEventNotification,
)
from telegram_supervisor.session_state import SessionActivityState, SessionOverview
from telegram_supervisor.supervisor import (
    InterruptRequestError,
    InvalidTaskError,
    ProjectStatus,
    Supervisor,
    SupervisorError,
    SupervisorStateError,
    TaskNotFoundError,
    TaskStateError,
    UnknownProjectError,
)
from telegram_supervisor.telegram_callbacks import (
    CallbackDataError,
    SessionCallbackCodec,
    format_callback_error,
)
from telegram_supervisor.telegram_formatting import bold, escape_html

logger = logging.getLogger(__name__)

COMMANDS = (
    "start",
    "help",
    "projects",
    "task",
    "status",
    "cancel",
    "sessions",
    "session",
    "history",
)

START_TEXT = (
    "<b>Welcome to the OpenCode Supervisor</b>\n\n"
    "This bot coordinates user-requested tasks across your configured OpenCode "
    "instances. Each project runs at most one task at a time; additional tasks "
    "wait in that project's FIFO queue. The supervisor only runs work you request.\n\n"
    "<b>Quick guide</b>\n"
    f"• List projects and availability: {escape_html('/projects')}\n"
    f"• Check queue/task details: {escape_html('/status [task_id]')}\n"
    f"• Submit a task: {escape_html('/task <project> <prompt>')}\n"
    "  Example: /task blender Fix the scene export script\n"
    f"• Cancel a queued task or interrupt a running task: "
    f"{escape_html('/cancel <task_id>')}\n\n"
    "<b>Browse OpenCode sessions</b>\n"
    "Sessions include work started from the TUI or other OpenCode clients, not "
    "only tasks submitted through Telegram.\n"
    f"• List recent sessions: {escape_html('/sessions <project> [limit]')}\n"
    "  Example: /sessions blender 10\n"
    f"• View session metadata and summary: "
    f"{escape_html('/session <project> <session_id|number>')}\n"
    "  Example: /session blender 1\n"
    f"• Inspect recent message history: "
    f"{escape_html('/history <project> <session_id|number> [limit]')}\n"
    "  Example: /history blender 1 10\n\n"
    "Use /help for the full command reference. Telegram notifications report "
    "completion summaries, files, commands/tests, and warnings when available."
)

HELP_TEXT = (
    "<b>OpenCode Supervisor help</b>\n\n"
    "<b>Projects</b>\n"
    "/start - Welcome and quick guide\n"
    "/help - Show this command reference\n"
    "/projects - List configured projects, OpenCode availability, and queues\n\n"
    "<b>Task management</b>\n"
    f"{escape_html('/task <project> <prompt>')} - Queue a task for a project\n"
    "  Example: /task blender Add a camera orbit helper\n"
    f"{escape_html('/status [task_id]')} - Show one task or your recent tasks\n"
    "  Example: /status abc123\n"
    f"{escape_html('/cancel <task_id>')} - Cancel a queued task or interrupt a running task\n"
    "  Example: /cancel abc123\n\n"
    "<b>Session inspection</b>\n"
    f"{escape_html('/sessions <project> [limit]')} - List recent OpenCode sessions\n"
    "  Example: /sessions blender 10\n"
    f"{escape_html('/session <project> <session_id|number>')} - "
    "Show session metadata and summary\n"
    "  Example: /session blender ses_abc123  or  /session blender 1\n"
    f"{escape_html('/history <project> <session_id|number> [limit]')} - "
    "Show recent messages\n"
    "  Example: /history blender ses_abc123 10  or  /history blender 1 10\n\n"
    "Session numbers come from the latest /sessions result for your account and "
    "project. Use a full session ID if you have not listed sessions recently."
)

DEFAULT_SESSION_LIMIT = 10
MAX_SESSION_LIMIT = 50
DEFAULT_HISTORY_LIMIT = 10
MAX_HISTORY_LIMIT = 50


class CommandParseError(ValueError):
    """Raised when a Telegram command cannot be parsed."""


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    name: str
    args: tuple[str, ...]
    raw_args: str


def parse_command(text: str | None) -> ParsedCommand:
    """Parse a Telegram slash command without performing authorization."""

    if not isinstance(text, str) or not text.strip():
        raise CommandParseError("Command must not be empty")
    stripped = text.strip()
    if not stripped.startswith("/"):
        raise CommandParseError("Commands must start with '/'")
    head, separator, remainder = stripped.partition(" ")
    token = head[1:]
    if not token:
        raise CommandParseError("Command name must not be empty")
    name = token.split("@", 1)[0].lower()
    if not name:
        raise CommandParseError("Command name must not be empty")
    raw_args = remainder.strip() if separator else ""
    args = tuple(raw_args.split()) if raw_args else ()
    return ParsedCommand(name=name, args=args, raw_args=raw_args)


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%d/%m/%Y %H:%M UTC")


_FAILURE_STAGE_LABELS = {
    "session_creation": "Session creation",
    "event_subscription": "Event subscription",
    "prompt_submission": "Prompt submission",
    "execution": "Execution",
    "recovery": "Recovery",
    "configuration": "Project configuration",
    "unexpected": "Supervisor internals",
}


def _infer_failure_stage(task: Task) -> str:
    if task.failure_stage:
        return task.failure_stage
    error = (task.error or "").casefold()
    if error.startswith("session creation failed"):
        return "session_creation"
    if error.startswith("event subscription failed"):
        return "event_subscription"
    if error.startswith("prompt submission failed"):
        return "prompt_submission"
    if error.startswith("outcome unknown after restart") or error.startswith(
        "multiple active tasks"
    ):
        return "recovery"
    if "no longer configured" in error:
        return "configuration"
    if error.startswith("unexpected supervisor error"):
        return "unexpected"
    return "execution"


def _failure_stage_label(task: Task) -> str:
    stage = _infer_failure_stage(task)
    return _FAILURE_STAGE_LABELS.get(stage, "Execution")


def _failure_stage_description(stage: str, task: Task) -> str:
    if stage == "session_creation":
        return (
            "The Supervisor could not create an OpenCode session. "
            "The task did not progress to execution."
        )
    if stage == "event_subscription":
        return (
            "The Supervisor could not subscribe to OpenCode execution events. "
            "The prompt was not submitted and the task did not progress to execution."
        )
    if stage == "prompt_submission":
        return (
            "The OpenCode session was created, but prompt submission was not confirmed. "
            "Execution was not confirmed or monitored to completion."
        )
    if stage == "execution":
        return "OpenCode reported an execution failure."
    if stage == "recovery":
        return (
            "The task outcome could not be safely confirmed during Supervisor recovery "
            "after a restart."
        )
    if stage == "configuration":
        return "The project configuration is not valid for this persisted task."
    if stage == "unexpected":
        return "The Supervisor encountered an internal error while managing this task."
    return "The task failed."


def _safe_project_status_reason(error: str | None) -> str:
    if not error:
        return "request failed"
    lowered = error.casefold()
    name = error.split(":", 1)[0]
    if "connection refused" in lowered:
        return "connection refused"
    if "dns resolution failed" in lowered or "getaddrinfo" in lowered:
        return "DNS resolution failed"
    if "tls" in lowered or "certificate" in lowered:
        return "TLS/certificate error"
    if "timed out" in lowered or "timeout" in name.casefold():
        return "request timed out"
    if "http 401" in lowered or "authentication" in lowered:
        return "HTTP 401 authentication failed"
    if "http 403" in lowered:
        return "HTTP 403 access denied"
    if "http 404" in lowered:
        return "HTTP 404 not found"
    if "http 5" in lowered:
        return "HTTP server error"
    if "Protocol" in name or "malformed" in lowered:
        return "unexpected response format"
    if "Connection" in name:
        return "connection failed"
    if "HTTP" in name:
        return "HTTP error"
    return "request failed"


def format_task_status(task: Task) -> str:
    """Format a task status response without credentials or hidden config."""

    lines = [
        f"Task: {escape_html(task.id)}",
        f"Project: {escape_html(task.project_id)}",
        f"Status: {escape_html(task.status.value)}",
    ]
    if task.outcome is not None:
        lines.append(f"Outcome: {escape_html(task.outcome)}")
    lines.append(f"Prompt: {escape_html(task.prompt)}")
    if task.session_id is not None:
        lines.append(f"Session: {escape_html(task.session_id)}")
    else:
        lines.append("Session: not recorded")
    if task.failure_stage is not None or task.status is TaskStatus.FAILED:
        lines.append(f"Stage: {escape_html(_failure_stage_label(task))}")
    lines.append(f"Submitted: {_format_datetime(task.created_at)}")
    if task.is_terminal:
        lines.append(f"Completed: {_format_datetime(task.updated_at)}")
    else:
        lines.append(f"Updated: {_format_datetime(task.updated_at)}")
    if task.result:
        lines.append(f"Result:\n{escape_html(task.result)}")
    if task.completion_report:
        lines.append(escape_html(task.completion_report))
    if task.error:
        lines.append(f"Error: {escape_html(task.error)}")
    return "\n".join(lines)


def format_task_notification(task: Task) -> str:
    """Format a detailed terminal task notification for Telegram."""

    lines: list[str] = []
    if task.status is TaskStatus.SUCCEEDED:
        lines.append(bold(f"✅ Task succeeded: {task.id} ({task.project_id})"))
    elif task.status is TaskStatus.FAILED:
        lines.append(bold("❌ Task failed"))
    elif task.status is TaskStatus.INTERRUPTED:
        lines.append(bold(f"⏹ Task interrupted: {task.id} ({task.project_id})"))
    elif task.status is TaskStatus.CANCELLED:
        lines.append(bold(f"🚫 Task cancelled: {task.id} ({task.project_id})"))
    else:
        lines.append(bold(f"Task {task.id} ({task.project_id}) finished: {task.status.value}"))

    lines.append(f"Project: {escape_html(task.project_id)}")
    lines.append(f"Task: {escape_html(task.id)}")
    lines.append(f"Task description: {escape_html(task.prompt)}")
    if task.session_id:
        lines.append(f"OpenCode session: {escape_html(task.session_id)}")
    else:
        lines.append("OpenCode session: not recorded")
    lines.append(f"Status: {escape_html(task.status.value)}")
    lines.append(f"Submitted: {_format_datetime(task.created_at)}")
    lines.append(f"Completed: {_format_datetime(task.updated_at)}")

    if task.status is TaskStatus.SUCCEEDED:
        lines.append(f"Outcome: {escape_html(task.outcome or 'succeeded')}")
        if task.result:
            lines.append(f"Summary:\n{escape_html(task.result)}")
        else:
            lines.append(
                "Summary unavailable: no final assistant response was recorded; "
                "see completion details below."
            )
        if task.completion_report:
            lines.append(escape_html(task.completion_report))
        lines.append(f"Diagnostic reference: {escape_html(task.id)}")
        return "\n".join(lines)

    if task.status is TaskStatus.FAILED:
        stage = _infer_failure_stage(task)
        lines.append(f"Outcome: {escape_html(task.outcome or 'failed')}")
        lines.append(f"Stage: {_failure_stage_label(task)}")
        lines.append("")
        lines.append(_failure_stage_description(stage, task))
        if task.error:
            lines.append("")
            lines.append(f"Details:\n{escape_html(task.error)}")
        advice = format_failure_advice(task.error or "", project_id=task.project_id)
        if advice:
            lines.append("")
            lines.append(escape_html(advice))
        lines.append("")
        lines.append(f"Diagnostic reference: {escape_html(task.id)}")
        return "\n".join(lines)

    if task.error:
        lines.append(f"Error:\n{escape_html(task.error)}")
    if task.result:
        lines.append(f"Result:\n{escape_html(task.result)}")
    if task.completion_report:
        lines.append(escape_html(task.completion_report))
    lines.append(f"Diagnostic reference: {escape_html(task.id)}")
    return "\n".join(lines)


_SESSION_NOTIFICATION_HEADINGS = {
    SessionEventKind.SESSION_CREATED: "OpenCode session created",
    SessionEventKind.EXECUTION_STARTED: "OpenCode execution started",
    SessionEventKind.EXECUTION_SUCCEEDED: "OpenCode execution succeeded",
    SessionEventKind.EXECUTION_FAILED: "OpenCode execution failed",
    SessionEventKind.EXECUTION_INTERRUPTED: "OpenCode execution interrupted",
}


def format_session_event_notification(notification: SessionEventNotification) -> str:
    """Format a proactive session/execution notification as Telegram HTML."""

    heading = _SESSION_NOTIFICATION_HEADINGS[notification.kind]
    lines = [
        bold(heading),
        f"Project: {escape_html(notification.project_id)}",
        f"Session: {escape_html(notification.session_title or 'Untitled session')}",
        f"Session ID: {escape_html(notification.session_id)}",
        f"Origin: {escape_html(notification.origin.value)}",
    ]
    timestamp = format_timestamp(notification.timestamp)
    if timestamp:
        label = "Created" if notification.kind is SessionEventKind.SESSION_CREATED else "Timestamp"
        lines.append(f"{label}: {escape_html(timestamp)}")
    if notification.kind is not SessionEventKind.SESSION_CREATED:
        associated = f"yes ({notification.task_id})" if notification.task_id is not None else "no"
        lines.append(f"Associated Supervisor task: {escape_html(associated)}")
    if notification.outcome is not None:
        lines.append(f"Outcome: {escape_html(notification.outcome)}")
    if notification.summary:
        lines.append(f"Summary: {escape_html(notification.summary)}")
    if notification.error:
        lines.append(f"Error: {escape_html(notification.error)}")
    if notification.reason:
        lines.append(f"Reason: {escape_html(notification.reason)}")
    return "\n".join(lines)


class CommandService:
    """Authorizes and handles Telegram commands using the supervisor core."""

    def __init__(
        self,
        supervisor: Supervisor,
        authorization: TelegramAuthorization,
        *,
        callback_codec: SessionCallbackCodec | None = None,
    ) -> None:
        self._supervisor = supervisor
        self._authorization = authorization
        self._session_selections: dict[tuple[int, str], list[str]] = {}
        self._callback_codec = callback_codec or SessionCallbackCodec()

    @property
    def callback_codec(self) -> SessionCallbackCodec:
        return self._callback_codec

    async def handle_callback(self, user_id: int | None, data: str | None) -> str:
        """Validate and execute a Telegram inline-keyboard session callback."""

        if not self._authorization.is_authorized(user_id):
            return "Unauthorized: you are not allowed to use this bot."
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return "Unauthorized: you are not allowed to use this bot."
        try:
            target = self._callback_codec.decode(data)
        except CallbackDataError as exc:
            return format_callback_error(
                f"Invalid or expired session action: {exc}. "
                "Use /sessions <project> to list sessions."
            )
        if target.action == "inspect":
            return await self.handle_session_inspection(
                user_id,
                target.project_id,
                target.session_id,
            )
        return await self.handle_session_history(
            user_id,
            target.project_id,
            target.session_id,
        )

    async def handle_session_inspection(
        self,
        user_id: int,
        project_id: str,
        session_id: str,
    ) -> str:
        """Reuse the `/session` inspection path for a resolved project/session."""

        return await self._handle_session(
            user_id,
            ParsedCommand(
                name="session",
                args=(project_id, session_id),
                raw_args=f"{project_id} {session_id}",
            ),
        )

    async def handle_session_history(
        self,
        user_id: int,
        project_id: str,
        session_id: str,
        *,
        limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> str:
        """Reuse the `/history` path for a resolved project/session."""

        return await self._handle_history(
            user_id,
            ParsedCommand(
                name="history",
                args=(project_id, session_id, str(limit)),
                raw_args=f"{project_id} {session_id} {limit}",
            ),
        )

    async def handle_message(self, user_id: int | None, text: str | None) -> str:
        """Return the reply text for one Telegram message."""

        if not self._authorization.is_authorized(user_id):
            return "Unauthorized: you are not allowed to use this bot."
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return "Unauthorized: you are not allowed to use this bot."

        try:
            command = parse_command(text)
        except CommandParseError as exc:
            return f"Invalid command: {exc}. Use /help for available commands."

        if command.name == "start":
            return START_TEXT
        if command.name == "help":
            return HELP_TEXT
        if command.name == "projects":
            return await self._handle_projects()
        if command.name == "task":
            return await self._handle_task(user_id, command)
        if command.name == "status":
            return await self._handle_status(user_id, command)
        if command.name == "cancel":
            return await self._handle_cancel(user_id, command)
        if command.name == "sessions":
            return await self._handle_sessions(user_id, command)
        if command.name == "session":
            return await self._handle_session(user_id, command)
        if command.name == "history":
            return await self._handle_history(user_id, command)
        return f"Unknown command '/{escape_html(command.name)}'. Use /help for available commands."

    @staticmethod
    def _unknown_project_message(exc: UnknownProjectError) -> str:
        available = ", ".join(exc.available_projects) or "(none)"
        return (
            f"Unknown project '{escape_html(exc.project_id)}'. "
            f"Available projects: {escape_html(available)}."
        )

    def _session_error_reply(
        self,
        title: str,
        exc: BaseException,
        *,
        project_id: str,
        session_id: str | None = None,
        operation: str | None = None,
        diagnostic_ref: str | None = None,
    ) -> str:
        detail = format_error_for_user(
            title,
            exc,
            project_id=project_id,
            session_id=session_id,
            operation=operation,
            diagnostic_ref=diagnostic_ref,
        )
        redactor = getattr(self._supervisor, "redact_text", None)
        if callable(redactor):
            detail = redactor(detail)
        return escape_html(detail)

    async def _handle_projects(self) -> str:
        status_getter = getattr(self._supervisor, "project_statuses", None)
        if not callable(status_getter):
            projects = self._supervisor.list_projects()
            if not projects:
                return "No projects configured."
            return "Configured projects: " + escape_html(", ".join(projects))
        try:
            statuses: list[ProjectStatus] = await status_getter()
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        if not statuses:
            return "No projects configured."

        lines = [bold("Configured projects")]
        for status in statuses:
            lines.append("")
            lines.append(bold(status.project_id))
            if status.reachable:
                version = f" (version {escape_html(status.version)})" if status.version else ""
                lines.append(f"OpenCode: reachable{version}")
            else:
                reason = _safe_project_status_reason(status.error)
                lines.append(f"OpenCode: unreachable ({escape_html(reason)})")
            if status.active_task_id is not None and status.active_status is not None:
                lines.append(
                    f"Active task: {escape_html(status.active_task_id)} "
                    f"({escape_html(status.active_status.value)})"
                )
            else:
                lines.append("Active task: none")
            lines.append(f"Queued tasks: {status.queued_tasks}")
        return "\n".join(lines)

    async def _handle_task(self, user_id: int, command: ParsedCommand) -> str:
        if not command.raw_args:
            return escape_html(
                "Usage: /task <project> <prompt> (example: /task blender Fix the scene export)"
            )
        parts = command.raw_args.split(maxsplit=1)
        project_id = parts[0]
        if len(parts) < 2 or not parts[1].strip():
            return escape_html("Usage: /task <project> <prompt> (prompt must not be empty)")
        prompt = parts[1]
        try:
            task = await self._supervisor.submit_task(project_id, user_id, prompt)
        except UnknownProjectError as exc:
            return self._unknown_project_message(exc)
        except InvalidTaskError as exc:
            return f"Cannot submit task: {escape_html(str(exc))}"
        except TaskStoreError:
            return "Cannot submit task: task persistence failed."
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except SupervisorError as exc:
            return f"Cannot submit task: {escape_html(str(exc))}"
        return (
            f"Task queued: {escape_html(task.id)}\n"
            f"Project: {escape_html(task.project_id)}\n"
            f"Status: {escape_html(task.status.value)}\n"
            f"Prompt: {escape_html(truncate_text(task.prompt, 500, label='prompt'))}\n"
            "You will receive a detailed notification when it finishes."
        )

    def _list_user_tasks(self, user_id: int) -> list[Task] | None:
        lister = getattr(self._supervisor, "list_tasks", None)
        if not callable(lister):
            return None
        tasks = lister()
        return [task for task in tasks if task.requester_telegram_id == user_id]

    async def _handle_status(self, user_id: int, command: ParsedCommand) -> str:
        if not command.args:
            tasks = self._list_user_tasks(user_id)
            if tasks is None:
                return escape_html("Usage: /status <task_id>")
            if not tasks:
                return "No tasks found for your account."
            recent = sorted(tasks, key=lambda task: (task.created_at, task.id), reverse=True)[:10]
            lines = [bold("Your recent tasks")]
            for index, task in enumerate(recent, start=1):
                lines.append("")
                lines.append(
                    bold(f"{index}. {task.id}") + f" — {escape_html(task.project_id)} — "
                    f"{escape_html(task.status.value)}"
                )
                lines.append(
                    f"   Prompt: {escape_html(truncate_text(task.prompt, 160, label='prompt'))}"
                )
                lines.append(f"   Updated: {_format_datetime(task.updated_at)}")
            lines.append("")
            lines.append(escape_html("Use /status <task_id> for full details."))
            return "\n".join(lines)

        if len(command.args) != 1:
            return escape_html("Usage: /status [task_id]")
        task_id = command.args[0]
        task = self._supervisor.get_task(task_id)
        if task is None or task.requester_telegram_id != user_id:
            return f"Task not found: {escape_html(task_id)}"
        return format_task_status(task)

    async def _handle_cancel(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) != 1:
            return escape_html("Usage: /cancel <task_id>")
        task_id = command.args[0]
        existing = self._supervisor.get_task(task_id)
        if existing is not None and existing.requester_telegram_id != user_id:
            return f"Task not found: {escape_html(task_id)}"
        try:
            task = await self._supervisor.cancel_task(task_id)
        except TaskNotFoundError:
            return f"Task not found: {escape_html(task_id)}"
        except TaskStateError as exc:
            return f"Cannot cancel task: {escape_html(str(exc))}"
        except InterruptRequestError as exc:
            return f"Interrupt request failed: {escape_html(str(exc))}"
        except TaskStoreError:
            return "Cannot cancel task: task persistence failed."
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except SupervisorError as exc:
            return f"Cannot cancel task: {escape_html(str(exc))}"
        if task.requester_telegram_id != user_id:
            return f"Task not found: {escape_html(task_id)}"
        if task.status is TaskStatus.CANCELLED:
            return f"Cancelled queued task {escape_html(task.id)}."
        if task.status is TaskStatus.INTERRUPTING:
            return (
                f"Interrupt requested for task {escape_html(task.id)}. "
                f"Status: {escape_html(task.status.value)}."
            )
        return f"Task {escape_html(task.id)} status: {escape_html(task.status.value)}"

    @staticmethod
    def _parse_limit(
        raw: str | None,
        *,
        default: int,
        maximum: int,
    ) -> tuple[int | None, str | None]:
        if raw is None:
            return default, None
        try:
            value = int(raw)
        except ValueError:
            return None, "Limit must be a positive integer."
        if value < 1 or value > maximum:
            return None, f"Limit must be between 1 and {maximum}."
        return value, None

    def _session_task(self, session_id: str) -> Task | None:
        lookup = getattr(self._supervisor, "get_task_by_session", None)
        if not callable(lookup):
            return None
        result = lookup(session_id)
        return result if isinstance(result, Task) else None

    def _format_session_origin(self, session: SessionInfo) -> str:
        task = self._session_task(session.id)
        if task is not None:
            return f"Supervisor task {task.id} ({task.status.value})"
        if session.title and session.title.startswith("Supervisor task "):
            return "Supervisor-managed session (task record unavailable)"
        return "External / origin unknown (External/OpenCode session; not created by Supervisor)"

    def _format_session_activity_lines(
        self,
        overview: SessionOverview,
        *,
        include_existence: bool = False,
    ) -> list[str]:
        activity = overview.activity
        lines: list[str] = []
        if include_existence:
            lines.append("Existence: present")
        lines.append(f"Execution activity: {escape_html(activity.state.value)}")
        if activity.state is SessionActivityState.UNKNOWN:
            detail = activity.detail or "Active-session status is unavailable"
            lines.append(f"Activity note: {escape_html(detail)}")
        if activity.active_status:
            lines.append(f"Active status: {escape_html(activity.active_status)}")
        lines.append(
            f"Last recorded outcome: {escape_html(activity.last_outcome or 'none recorded')}"
        )
        return lines

    def _format_session_latest_message_line(self, overview: SessionOverview) -> str:
        if overview.latest_message is not None:
            summary = format_latest_message_summary(overview.latest_message)
            return f"Latest message: {escape_html(summary)}"
        if overview.latest_message_error:
            return f"Latest message: unavailable ({escape_html(overview.latest_message_error)})"
        return "Latest message: none recorded"

    def _format_session_list(
        self,
        project_id: str,
        overviews: list[SessionOverview],
    ) -> str:
        if not overviews:
            return f"No sessions found for {escape_html(project_id)}."
        lines = [
            bold(f"OpenCode Sessions — {project_id}"),
            f"Recent sessions for {escape_html(project_id)}:",
        ]
        for index, overview in enumerate(overviews, start=1):
            session = overview.session
            title = session.title or "Untitled session"
            created = format_timestamp(overview.created_at)
            last_activity = format_timestamp(overview.last_activity_at)
            lines.append("")
            lines.append(bold(f"{index}. {title}"))
            lines.append(f"   State: {escape_html(overview.activity.state.value)}")
            lines.append(f"   Origin: {escape_html(self._format_session_origin(session))}")
            lines.append(f"   Created: {escape_html(created) if created else 'unknown'}")
            lines.append(
                f"   Last activity: {escape_html(last_activity) if last_activity else 'unknown'}"
            )
            lines.append(f"   Session: {escape_html(session.id)}")
            if overview.activity.last_outcome is not None:
                lines.append(
                    f"   Last recorded outcome: {escape_html(overview.activity.last_outcome)}"
                )
            if overview.activity.state is SessionActivityState.UNKNOWN:
                detail = overview.activity.detail or "Active-session status is unavailable"
                lines.append(f"   Activity note: {escape_html(detail)}")
            lines.append(f"   {self._format_session_latest_message_line(overview)}")
        lines.append("")
        lines.append(
            escape_html(
                "Use /session <project> <number or session_id> or "
                "/history <project> <number or session_id> [limit]."
            )
        )
        return "\n".join(lines)

    def _resolve_session_ref(
        self,
        user_id: int,
        project_id: str,
        reference: str,
    ) -> tuple[str | None, str | None]:
        if reference.isdigit():
            ids = self._session_selections.get((user_id, project_id), [])
            index = int(reference)
            if index < 1 or index > len(ids):
                return (
                    None,
                    f"Session number {escape_html(reference)} is not available. "
                    f"Run /sessions {escape_html(project_id)} first or use a full session ID.",
                )
            return ids[index - 1], None
        if not reference.startswith("ses"):
            return (
                None,
                f"Invalid session ID '{escape_html(reference)}'. "
                f"Use /sessions {escape_html(project_id)} to list sessions.",
            )
        return reference, None

    @staticmethod
    def _exception_stage(exc: BaseException) -> str:
        if isinstance(exc, OpenCodeProtocolError):
            return "response parsing/validation"
        if isinstance(exc, OpenCodeHTTPError):
            return "OpenCode HTTP retrieval"
        if isinstance(exc, (OpenCodeConnectionError, OpenCodeTimeoutError)):
            return "OpenCode communication"
        return "processing"

    def _log_session_error(
        self,
        operation: str,
        project_id: str,
        exc: BaseException,
        *,
        session_id: str | None = None,
    ) -> None:
        if isinstance(exc, UnknownProjectError):
            return
        detail = sanitize_diagnostic_text(
            f"{type(exc).__name__}: {exc}",
            max_length=1000,
        )
        redactor = getattr(self._supervisor, "redact_text", None)
        if callable(redactor):
            detail = redactor(detail)
        logger.warning(
            "session.operation_failed operation=%s project=%s session=%s stage=%s error=%s",
            operation,
            project_id,
            session_id or "none",
            self._exception_stage(exc),
            detail,
        )

    async def _handle_sessions(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) not in (1, 2):
            return escape_html("Usage: /sessions <project> [limit] (example: /sessions blender 10)")
        project_id = command.args[0]
        limit, limit_error = self._parse_limit(
            command.args[1] if len(command.args) == 2 else None,
            default=DEFAULT_SESSION_LIMIT,
            maximum=MAX_SESSION_LIMIT,
        )
        if limit_error is not None:
            return escape_html(limit_error)
        assert limit is not None
        try:
            overviews = await self._supervisor.inspect_sessions(
                project_id,
                limit=limit,
                order="desc",
            )
        except UnknownProjectError as exc:
            return self._unknown_project_message(exc)
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except OpenCodeError as exc:
            self._log_session_error("Listing sessions", project_id, exc)
            return self._session_error_reply(
                f"Could not list sessions for project '{project_id}'",
                exc,
                project_id=project_id,
                operation="Session listing",
                diagnostic_ref=f"sessions:{project_id}",
            )
        except SupervisorError as exc:
            return f"Could not list sessions: {escape_html(str(exc))}"
        self._session_selections[(user_id, project_id)] = [
            overview.session.id for overview in overviews
        ]
        return self._format_session_list(project_id, overviews)

    async def _handle_session(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) != 2:
            return escape_html(
                "Usage: /session <project> <session_id|number> "
                "(example: /session blender ses_abc123)"
            )
        project_id, reference = command.args
        session_id, error = self._resolve_session_ref(user_id, project_id, reference)
        if error is not None:
            return error
        assert session_id is not None

        try:
            overview = await self._supervisor.get_session_overview(
                project_id,
                session_id,
                include_latest_message=True,
            )
        except UnknownProjectError as exc:
            return self._unknown_project_message(exc)
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except OpenCodeHTTPError as exc:
            if exc.status_code == 404:
                return self._session_error_reply(
                    f"Session not found: {session_id} in project {project_id}",
                    exc,
                    project_id=project_id,
                    session_id=session_id,
                    operation="Session metadata retrieval",
                    diagnostic_ref=f"session:{project_id}:{session_id}",
                )
            if exc.status_code == 400:
                return escape_html(f"Invalid session ID: {session_id} (project {project_id}).")
            self._log_session_error(
                "Retrieving session",
                project_id,
                exc,
                session_id=session_id,
            )
            return self._session_error_reply(
                f"Could not retrieve session '{session_id}'",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session metadata retrieval",
                diagnostic_ref=f"session:{project_id}:{session_id}",
            )
        except OpenCodeError as exc:
            self._log_session_error(
                "Retrieving session",
                project_id,
                exc,
                session_id=session_id,
            )
            return self._session_error_reply(
                f"Could not retrieve session '{session_id}'",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session metadata retrieval",
                diagnostic_ref=f"session:{project_id}:{session_id}",
            )
        except SupervisorError as exc:
            return f"Could not retrieve session: {escape_html(str(exc))}"
        session = overview.session

        summary_text: str
        try:
            messages_envelope = await self._supervisor.get_messages(
                project_id,
                session_id,
                limit=20,
                order="desc",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_session_error(
                "Retrieving session summary",
                project_id,
                exc,
                session_id=session_id,
            )
            error_detail = format_error_for_user(
                "Summary unavailable: could not retrieve session messages",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session summary retrieval",
                diagnostic_ref=f"summary:{project_id}:{session_id}",
            )
            summary_text = error_detail
        else:
            try:
                chronological = messages_envelope.model_copy(
                    update={"data": list(reversed(messages_envelope.data))}
                )
                summary_text = format_session_summary(chronological)
            except Exception as exc:
                self._log_session_error(
                    "Formatting session summary",
                    project_id,
                    exc,
                    session_id=session_id,
                )
                summary_text = format_error_for_user(
                    "Summary unavailable: could not format session history",
                    exc,
                    project_id=project_id,
                    session_id=session_id,
                    operation="Session summary formatting",
                    diagnostic_ref=f"summary:{project_id}:{session_id}",
                )

        created = format_timestamp(overview.created_at)
        last_activity = format_timestamp(overview.last_activity_at)
        task = self._session_task(session.id)
        associated_task = (
            f"Supervisor task {task.id} ({task.status.value})"
            if task is not None
            else "none (external/TUI session)"
        )
        lines = [
            bold(f"Session: {session.id}"),
            f"Project: {escape_html(project_id)}",
            f"Title: {escape_html(session.title or 'Untitled session')}",
            *self._format_session_activity_lines(overview, include_existence=True),
            f"Origin: {escape_html(self._format_session_origin(session))}",
            f"Associated Supervisor task: {escape_html(associated_task)}",
            f"Created: {escape_html(created) if created else 'unknown'}",
            f"Last activity: {escape_html(last_activity) if last_activity else 'unknown'}",
            self._format_session_latest_message_line(overview),
        ]
        if session.agent:
            lines.append(f"Agent: {escape_html(session.agent)}")
        if session.model:
            lines.append(
                f"Model: {escape_html(session.model.provider_id)}/{escape_html(session.model.id)}"
            )
        lines.append(f"Directory: {escape_html(session.location.directory)}")
        if session.parent_id:
            lines.append(f"Parent session: {escape_html(session.parent_id)}")
        lines.append("")
        lines.append(bold("Summary"))
        lines.append(escape_html(summary_text))
        lines.append("")
        lines.append(
            f"Use /history {escape_html(project_id)} {escape_html(session.id)} [limit] "
            "to inspect messages."
        )
        return "\n".join(lines)

    async def _handle_history(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) not in (2, 3):
            return escape_html(
                "Usage: /history <project> <session_id|number> [limit] "
                "(example: /history blender ses_abc123 10)"
            )
        project_id = command.args[0]
        reference = command.args[1]
        session_id, error = self._resolve_session_ref(user_id, project_id, reference)
        if error is not None:
            return error
        assert session_id is not None
        limit, limit_error = self._parse_limit(
            command.args[2] if len(command.args) == 3 else None,
            default=DEFAULT_HISTORY_LIMIT,
            maximum=MAX_HISTORY_LIMIT,
        )
        if limit_error is not None:
            return escape_html(limit_error)
        assert limit is not None

        try:
            envelope = await self._supervisor.get_messages(
                project_id,
                session_id,
                limit=limit,
                order="desc",
            )
        except UnknownProjectError as exc:
            return self._unknown_project_message(exc)
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except OpenCodeHTTPError as exc:
            if exc.status_code == 404:
                return self._session_error_reply(
                    f"Session not found: {session_id} in project {project_id}",
                    exc,
                    project_id=project_id,
                    session_id=session_id,
                    operation="Session history retrieval",
                    diagnostic_ref=f"history:{project_id}:{session_id}",
                )
            if exc.status_code == 400:
                return escape_html(
                    f"Invalid session ID or history query: {session_id} (project {project_id})."
                )
            self._log_session_error(
                "Retrieving history",
                project_id,
                exc,
                session_id=session_id,
            )
            return self._session_error_reply(
                f"Could not retrieve history for session '{session_id}'",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session history retrieval",
                diagnostic_ref=f"history:{project_id}:{session_id}",
            )
        except OpenCodeError as exc:
            self._log_session_error(
                "Retrieving history",
                project_id,
                exc,
                session_id=session_id,
            )
            return self._session_error_reply(
                f"Could not retrieve history for session '{session_id}'",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session history retrieval",
                diagnostic_ref=f"history:{project_id}:{session_id}",
            )
        except SupervisorError as exc:
            return f"Could not retrieve history: {escape_html(str(exc))}"

        messages = list(reversed(envelope.data))
        if not messages:
            return (
                f"No messages found for session {escape_html(session_id)} "
                f"in project {escape_html(project_id)}."
            )
        try:
            rendered = [escape_html(format_session_message(message)) for message in messages]
        except Exception as exc:
            self._log_session_error(
                "Formatting history",
                project_id,
                exc,
                session_id=session_id,
            )
            return self._session_error_reply(
                f"Could not format history for session '{session_id}'",
                exc,
                project_id=project_id,
                session_id=session_id,
                operation="Session history formatting",
                diagnostic_ref=f"history:{project_id}:{session_id}",
            )
        overview: SessionOverview | None = None
        get_overview = getattr(self._supervisor, "get_session_overview", None)
        if callable(get_overview):
            try:
                overview = await get_overview(
                    project_id,
                    session_id,
                    include_latest_message=False,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log_session_error(
                    "Retrieving history session metadata",
                    project_id,
                    exc,
                    session_id=session_id,
                )
        lines = [bold(f"History for {project_id} / {session_id}")]
        if overview is not None:
            session = overview.session
            last_activity = format_timestamp(overview.last_activity_at)
            lines.append(f"Title: {escape_html(session.title or 'Untitled session')}")
            lines.extend(self._format_session_activity_lines(overview))
            lines.append(f"Origin: {escape_html(self._format_session_origin(session))}")
            lines.append(
                f"Last activity: {escape_html(last_activity) if last_activity else 'unknown'}"
            )
        lines.append(f"Showing the latest {len(messages)} message(s) in chronological order.")
        if len(messages) >= limit:
            lines.append(
                "Older messages may be omitted; request a larger limit "
                f"(up to {MAX_HISTORY_LIMIT})."
            )
        lines.append("")
        lines.append("\n\n".join(rendered))
        return "\n".join(lines)
