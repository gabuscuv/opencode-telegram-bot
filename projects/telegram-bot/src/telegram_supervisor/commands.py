"""Telegram command parsing and service logic independent of Telegram networking."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.opencode_models import SessionInfo, SessionList
from telegram_supervisor.persistence import TaskStoreError
from telegram_supervisor.session_history import (
    format_session_message,
    format_session_summary,
    format_timestamp,
    truncate_text,
)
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
from telegram_supervisor.telegram_formatting import escape_html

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
    "• List projects and availability: /projects\n"
    "• Check queue/task details: /status [task_id]\n"
    "• Submit a task: /task &lt;project&gt; &lt;prompt&gt;\n"
    "  Example: /task blender Fix the scene export script\n"
    "• Cancel a queued task or interrupt a running task: /cancel &lt;task_id&gt;\n\n"
    "<b>Browse OpenCode sessions</b>\n"
    "Sessions include work started from the TUI or other OpenCode clients, not "
    "only tasks submitted through Telegram.\n"
    "• List recent sessions: /sessions &lt;project&gt; [limit]\n"
    "  Example: /sessions blender 10\n"
    "• View session metadata and summary: /session &lt;project&gt; &lt;session_id|number&gt;\n"
    "  Example: /session blender 1\n"
    "• Inspect recent message history: /history &lt;project&gt; &lt;session_id|number&gt; [limit]\n"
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
    "/task &lt;project&gt; &lt;prompt&gt; - Queue a task for a project\n"
    "  Example: /task blender Add a camera orbit helper\n"
    "/status [task_id] - Show one task or your recent tasks\n"
    "  Example: /status abc123\n"
    "/cancel &lt;task_id&gt; - Cancel a queued task or interrupt a running task\n"
    "  Example: /cancel abc123\n\n"
    "<b>Session inspection</b>\n"
    "/sessions &lt;project&gt; [limit] - List recent OpenCode sessions\n"
    "  Example: /sessions blender 10\n"
    "/session &lt;project&gt; &lt;session_id|number&gt; - Show session metadata and summary\n"
    "  Example: /session blender ses_abc123  or  /session blender 1\n"
    "/history &lt;project&gt; &lt;session_id|number&gt; [limit] - Show recent messages\n"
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


def _safe_error_reason(exc: BaseException) -> str:
    if isinstance(exc, OpenCodeTimeoutError):
        return "request timed out"
    if isinstance(exc, OpenCodeConnectionError):
        return "connection failed"
    if isinstance(exc, OpenCodeHTTPError):
        if exc.status_code == 401:
            return "authentication failed"
        if exc.status_code == 403:
            return "access denied"
        return f"HTTP {exc.status_code} error"
    if isinstance(exc, OpenCodeProtocolError):
        return "unexpected response format"
    if isinstance(exc, OpenCodeError):
        return "OpenCode request failed"
    return "request failed"


def _safe_project_status_reason(error: str | None) -> str:
    if not error:
        return "request failed"
    name = error.split(":", 1)[0]
    if "Timeout" in name:
        return "request timed out"
    if "Connection" in name:
        return "connection failed"
    if "HTTP" in name and "Protocol" not in name:
        return "HTTP error"
    if "Protocol" in name:
        return "unexpected response format"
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

    heading = (
        f"Task {escape_html(task.id)} ({escape_html(task.project_id)}) "
        f"finished: {escape_html(task.status.value)}"
    )
    lines = [f"<b>{heading}</b>"]
    lines.append(f"Project: {escape_html(task.project_id)}")
    lines.append(f"Task description: {escape_html(task.prompt)}")
    if task.session_id:
        lines.append(f"OpenCode session: {escape_html(task.session_id)}")
    lines.append(f"Submitted: {_format_datetime(task.created_at)}")
    lines.append(f"Completed: {_format_datetime(task.updated_at)}")

    if task.status is TaskStatus.SUCCEEDED:
        if task.result:
            lines.append(f"Summary:\n{escape_html(task.result)}")
        else:
            lines.append(
                "Summary unavailable: no final assistant response was recorded; "
                "see completion details below."
            )
        if task.completion_report:
            lines.append(escape_html(task.completion_report))
    else:
        if task.error:
            lines.append(f"Error: {escape_html(task.error)}")
        if task.result:
            lines.append(f"Result:\n{escape_html(task.result)}")
        if task.completion_report:
            lines.append(escape_html(task.completion_report))
    return "\n".join(lines)


class CommandService:
    """Authorizes and handles Telegram commands using the supervisor core."""

    def __init__(
        self,
        supervisor: Supervisor,
        authorization: TelegramAuthorization,
    ) -> None:
        self._supervisor = supervisor
        self._authorization = authorization
        self._session_selections: dict[tuple[int, str], list[str]] = {}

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

    @staticmethod
    def _opencode_error_message(prefix: str, exc: BaseException) -> str:
        return f"{prefix}: {_safe_error_reason(exc)}."

    async def _handle_projects(self) -> str:
        status_getter = getattr(self._supervisor, "project_statuses", None)
        if not callable(status_getter):
            projects = self._supervisor.list_projects()
            if not projects:
                return "No projects configured."
            return "Configured projects: " + ", ".join(projects)

        try:
            statuses: list[ProjectStatus] = await status_getter()
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        if not statuses:
            return "No projects configured."

        lines = ["<b>Configured projects</b>"]
        for status in statuses:
            lines.append("")
            lines.append(f"<b>{escape_html(status.project_id)}</b>")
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
            return "Usage: /task <project> <prompt> (example: /task blender Fix the scene export)"
        parts = command.raw_args.split(maxsplit=1)
        project_id = parts[0]
        if len(parts) < 2 or not parts[1].strip():
            return "Usage: /task <project> <prompt> (prompt must not be empty)"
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
                return "Usage: /status <task_id>"
            if not tasks:
                return "No tasks found for your account."
            recent = sorted(tasks, key=lambda task: (task.created_at, task.id), reverse=True)[:10]
            lines = ["<b>Your recent tasks</b>"]
            for index, task in enumerate(recent, start=1):
                lines.append("")
                lines.append(
                    f"<b>{index}. {escape_html(task.id)}</b> — "
                    f"{escape_html(task.project_id)} — "
                    f"{escape_html(task.status.value)}"
                )
                lines.append(
                    f"   Prompt: {escape_html(truncate_text(task.prompt, 160, label='prompt'))}"
                )
                lines.append(f"   Updated: {_format_datetime(task.updated_at)}")
            lines.append("")
            lines.append("Use /status <task_id> for full details.")
            return "\n".join(lines)

        if len(command.args) != 1:
            return "Usage: /status [task_id]"
        task_id = command.args[0]
        task = self._supervisor.get_task(task_id)
        if task is None or task.requester_telegram_id != user_id:
            return f"Task not found: {escape_html(task_id)}"
        return format_task_status(task)

    async def _handle_cancel(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) != 1:
            return "Usage: /cancel <task_id>"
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
            return f"Supervisor task {escape_html(task.id)} ({escape_html(task.status.value)})"
        if session.title and session.title.startswith("Supervisor task "):
            return "Supervisor-managed session (task record unavailable)"
        return "External/OpenCode session (not created by Supervisor)"

    def _format_session_list(self, project_id: str, session_list: SessionList) -> str:
        sessions = session_list.data
        if not sessions:
            return f"No sessions found for {escape_html(project_id)}."
        lines = [f"<b>Recent sessions for {escape_html(project_id)}:</b>"]
        for index, session in enumerate(sessions, start=1):
            title = session.title or "Untitled session"
            updated = format_timestamp(session.time.updated) or format_timestamp(
                session.time.created
            )
            lines.append("")
            lines.append(f"<b>{index}. {escape_html(title)}</b>")
            if updated:
                lines.append(f"   Updated: {escape_html(updated)}")
            lines.append(f"   Session: {escape_html(session.id)}")
            lines.append(f"   Origin: {self._format_session_origin(session)}")
            if session.outcome is not None:
                lines.append(f"   Outcome: {escape_html(session.outcome)}")
        lines.append("")
        lines.append(
            "Use /session <project> <number or session_id> or "
            "/history <project> <number or session_id> [limit]."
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

    def _log_session_error(self, operation: str, project_id: str, exc: BaseException) -> None:
        if isinstance(exc, UnknownProjectError):
            return
        logger.warning(
            "%s failed for project %s: %s: %s",
            operation,
            project_id,
            type(exc).__name__,
            exc,
        )

    async def _handle_sessions(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) not in (1, 2):
            return "Usage: /sessions <project> [limit] (example: /sessions blender 10)"
        project_id = command.args[0]
        limit, limit_error = self._parse_limit(
            command.args[1] if len(command.args) == 2 else None,
            default=DEFAULT_SESSION_LIMIT,
            maximum=MAX_SESSION_LIMIT,
        )
        if limit_error is not None:
            return limit_error
        assert limit is not None
        try:
            session_list = await self._supervisor.list_sessions(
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
            return self._opencode_error_message(
                f"Could not list sessions for '{escape_html(project_id)}'",
                exc,
            )
        except SupervisorError as exc:
            return f"Could not list sessions: {escape_html(str(exc))}"
        self._session_selections[(user_id, project_id)] = [
            session.id for session in session_list.data
        ]
        return self._format_session_list(project_id, session_list)

    async def _handle_session(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) != 2:
            return (
                "Usage: /session <project> <session_id|number> "
                "(example: /session blender ses_abc123)"
            )
        project_id, reference = command.args
        session_id, error = self._resolve_session_ref(user_id, project_id, reference)
        if error is not None:
            return error
        assert session_id is not None

        try:
            session = await self._supervisor.get_session(project_id, session_id)
        except UnknownProjectError as exc:
            return self._unknown_project_message(exc)
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {escape_html(str(exc))}"
        except OpenCodeHTTPError as exc:
            if exc.status_code == 404:
                return (
                    f"Session not found: {escape_html(session_id)} "
                    f"in project {escape_html(project_id)}."
                )
            if exc.status_code == 400:
                return f"Invalid session ID: {escape_html(session_id)}."
            self._log_session_error("Retrieving session", project_id, exc)
            return self._opencode_error_message(
                f"Could not retrieve session '{escape_html(session_id)}'",
                exc,
            )
        except OpenCodeError as exc:
            self._log_session_error("Retrieving session", project_id, exc)
            return self._opencode_error_message(
                f"Could not retrieve session '{escape_html(session_id)}'",
                exc,
            )
        except SupervisorError as exc:
            return f"Could not retrieve session: {escape_html(str(exc))}"

        summary_text: str
        try:
            messages_envelope = await self._supervisor.get_messages(
                project_id,
                session_id,
                limit=20,
                order="desc",
            )
            chronological = messages_envelope.model_copy(
                update={"data": list(reversed(messages_envelope.data))}
            )
            summary_text = format_session_summary(chronological)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_session_error("Retrieving session summary", project_id, exc)
            summary_text = "Summary unavailable: session messages could not be retrieved."

        lines = [
            f"<b>Session: {escape_html(session.id)}</b>",
            f"Project: {escape_html(project_id)}",
            f"Title: {escape_html(session.title or 'Untitled session')}",
            f"Origin: {self._format_session_origin(session)}",
            f"Outcome: {escape_html(session.outcome or 'not recorded')}",
            f"Created: {escape_html(format_timestamp(session.time.created) or 'unknown')}",
            f"Updated: {escape_html(format_timestamp(session.time.updated) or 'unknown')}",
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
        lines.append("<b>Summary</b>")
        lines.append(escape_html(summary_text))
        lines.append("")
        lines.append(
            f"Use /history {escape_html(project_id)} {escape_html(session.id)} [limit] "
            "to inspect messages."
        )
        return "\n".join(lines)

    async def _handle_history(self, user_id: int, command: ParsedCommand) -> str:
        if len(command.args) not in (2, 3):
            return (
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
            return limit_error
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
                return (
                    f"Session not found: {escape_html(session_id)} "
                    f"in project {escape_html(project_id)}."
                )
            if exc.status_code == 400:
                return f"Invalid session ID or history query: {escape_html(session_id)}."
            self._log_session_error("Retrieving history", project_id, exc)
            return self._opencode_error_message(
                f"Could not retrieve history for session '{escape_html(session_id)}'",
                exc,
            )
        except OpenCodeError as exc:
            self._log_session_error("Retrieving history", project_id, exc)
            return self._opencode_error_message(
                f"Could not retrieve history for session '{escape_html(session_id)}'",
                exc,
            )
        except SupervisorError as exc:
            return f"Could not retrieve history: {escape_html(str(exc))}"

        messages = list(reversed(envelope.data))
        if not messages:
            return (
                f"No messages found for session {escape_html(session_id)} "
                f"in project {escape_html(project_id)}."
            )
        lines = [
            f"<b>History for {escape_html(project_id)} / {escape_html(session_id)}</b>",
            f"Showing the latest {len(messages)} message(s) in chronological order.",
        ]
        if len(messages) >= limit:
            lines.append(
                "Older messages may be omitted; request a larger limit "
                f"(up to {MAX_HISTORY_LIMIT})."
            )
        lines.append("")
        rendered = [escape_html(format_session_message(message)) for message in messages]
        lines.append("\n\n".join(rendered))
        return "\n".join(lines)
