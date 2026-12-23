"""Telegram command parsing and service logic independent of Telegram networking."""

from __future__ import annotations

from dataclasses import dataclass

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.persistence import TaskStoreError
from telegram_supervisor.supervisor import (
    InterruptRequestError,
    InvalidTaskError,
    Supervisor,
    SupervisorError,
    SupervisorStateError,
    TaskNotFoundError,
    TaskStateError,
    UnknownProjectError,
)

COMMANDS = ("help", "projects", "task", "status", "cancel")

HELP_TEXT = (
    "Available commands:\n"
    "/help - Show this message\n"
    "/projects - List configured projects\n"
    "/task <project> <prompt> - Queue a task for a project\n"
    "/status <task_id> - Show task status and result/error\n"
    "/cancel <task_id> - Cancel a queued task or interrupt a running task"
)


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


def format_task_status(task: Task) -> str:
    """Format a task status response without credentials or hidden config."""

    lines = [
        f"Task: {task.id}",
        f"Project: {task.project_id}",
        f"Status: {task.status.value}",
    ]
    if task.outcome is not None:
        lines.append(f"Outcome: {task.outcome}")
    if task.result:
        lines.append(f"Result:\n{task.result}")
    if task.error:
        lines.append(f"Error: {task.error}")
    return "\n".join(lines)


def format_task_notification(task: Task) -> str:
    """Format a terminal task notification for the requesting Telegram user."""

    lines = [
        f"Task {task.id} ({task.project_id}) finished: {task.status.value}",
    ]
    if task.result:
        lines.append(f"Result:\n{task.result}")
    if task.error:
        lines.append(f"Error: {task.error}")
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

        if command.name == "help":
            return HELP_TEXT
        if command.name == "projects":
            return self._handle_projects()
        if command.name == "task":
            return await self._handle_task(user_id, command)
        if command.name == "status":
            return self._handle_status(command)
        if command.name == "cancel":
            return await self._handle_cancel(command)
        return f"Unknown command '/{command.name}'. Use /help for available commands."

    def _handle_projects(self) -> str:
        projects = self._supervisor.list_projects()
        if not projects:
            return "No projects configured."
        return "Configured projects: " + ", ".join(projects)

    async def _handle_task(self, user_id: int, command: ParsedCommand) -> str:
        if not command.raw_args:
            return "Usage: /task <project> <prompt>"
        parts = command.raw_args.split(maxsplit=1)
        project_id = parts[0]
        if len(parts) < 2 or not parts[1].strip():
            return "Usage: /task <project> <prompt> (prompt must not be empty)"
        prompt = parts[1]
        try:
            task = await self._supervisor.submit_task(project_id, user_id, prompt)
        except UnknownProjectError as exc:
            available = ", ".join(exc.available_projects) or "(none)"
            return f"Unknown project '{exc.project_id}'. Available projects: {available}."
        except InvalidTaskError as exc:
            return f"Cannot submit task: {exc}"
        except TaskStoreError:
            return "Cannot submit task: task persistence failed."
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {exc}"
        except SupervisorError as exc:
            return f"Cannot submit task: {exc}"
        return f"Task queued: {task.id}\nProject: {task.project_id}\nStatus: {task.status.value}"

    def _handle_status(self, command: ParsedCommand) -> str:
        if len(command.args) != 1:
            return "Usage: /status <task_id>"
        task_id = command.args[0]
        task = self._supervisor.get_task(task_id)
        if task is None:
            return f"Task not found: {task_id}"
        return format_task_status(task)

    async def _handle_cancel(self, command: ParsedCommand) -> str:
        if len(command.args) != 1:
            return "Usage: /cancel <task_id>"
        task_id = command.args[0]
        try:
            task = await self._supervisor.cancel_task(task_id)
        except TaskNotFoundError:
            return f"Task not found: {task_id}"
        except TaskStateError as exc:
            return f"Cannot cancel task: {exc}"
        except InterruptRequestError as exc:
            return f"Interrupt request failed: {exc}"
        except TaskStoreError:
            return "Cannot cancel task: task persistence failed."
        except SupervisorStateError as exc:
            return f"Supervisor unavailable: {exc}"
        except SupervisorError as exc:
            return f"Cannot cancel task: {exc}"
        if task.status is TaskStatus.CANCELLED:
            return f"Cancelled queued task {task.id}."
        if task.status is TaskStatus.INTERRUPTING:
            return f"Interrupt requested for task {task.id}. Status: INTERRUPTING."
        return f"Task {task.id} status: {task.status.value}"
