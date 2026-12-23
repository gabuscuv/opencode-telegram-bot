from __future__ import annotations

from pathlib import Path

import pytest

from telegram_supervisor.auth import TelegramAuthorization
from telegram_supervisor.commands import (
    HELP_TEXT,
    CommandParseError,
    CommandService,
    format_task_notification,
    format_task_status,
    parse_command,
)
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.persistence import TaskStoreError
from telegram_supervisor.supervisor import (
    InterruptRequestError,
    InvalidTaskError,
    Supervisor,
    SupervisorStateError,
    TaskNotFoundError,
    TaskStateError,
    UnknownProjectError,
)
from tests.support import FakeOpenCodeClient, make_project, make_store


class StubSupervisor:
    def __init__(self) -> None:
        self.projects = ["blender", "dotnet"]
        self.tasks: dict[str, Task] = {}
        self.list_projects_calls = 0
        self.get_task_calls: list[str] = []
        self.submit_calls: list[tuple[str, int, str]] = []
        self.cancel_calls: list[str] = []
        self.submit_error: Exception | None = None
        self.cancel_result: Task | Exception | None = None

    def list_projects(self) -> list[str]:
        self.list_projects_calls += 1
        return list(self.projects)

    def get_task(self, task_id: str) -> Task | None:
        self.get_task_calls.append(task_id)
        return self.tasks.get(task_id)

    async def submit_task(
        self,
        project_id: str,
        requester_telegram_id: int,
        prompt: str,
    ) -> Task:
        self.submit_calls.append((project_id, requester_telegram_id, prompt))
        if self.submit_error is not None:
            raise self.submit_error
        task = Task.create(
            task_id="task-created",
            project_id=project_id,
            requester_telegram_id=requester_telegram_id,
            prompt=prompt,
        )
        self.tasks[task.id] = task
        return task

    async def cancel_task(self, task_id: str) -> Task:
        self.cancel_calls.append(task_id)
        if isinstance(self.cancel_result, Exception):
            raise self.cancel_result
        if self.cancel_result is None:
            raise TaskNotFoundError(task_id)
        return self.cancel_result


def make_service(
    stub: StubSupervisor,
    allowed: list[int] | None = None,
) -> CommandService:
    return CommandService(
        stub,  # type: ignore[arg-type]
        TelegramAuthorization(allowed if allowed is not None else [101]),
    )


def make_transitioned_task(
    target: TaskStatus,
    *,
    task_id: str = "task-1",
) -> Task:
    task = Task.create(
        task_id=task_id,
        project_id="blender",
        requester_telegram_id=101,
        prompt="prompt",
    )
    if target is TaskStatus.QUEUED:
        return task
    task.transition_to(TaskStatus.DISPATCHING)
    task.attach_session("ses_1")
    if target is TaskStatus.DISPATCHING:
        return task
    task.transition_to(TaskStatus.RUNNING)
    if target is TaskStatus.RUNNING:
        return task
    if target is TaskStatus.SUCCEEDED:
        task.transition_to(
            TaskStatus.SUCCEEDED,
            outcome="succeeded",
            result="assistant result",
        )
    elif target is TaskStatus.FAILED:
        task.transition_to(
            TaskStatus.FAILED,
            outcome="failed",
            error="failure detail",
        )
    elif target is TaskStatus.INTERRUPTING:
        task.transition_to(TaskStatus.INTERRUPTING)
    elif target is TaskStatus.INTERRUPTED:
        task.transition_to(TaskStatus.INTERRUPTING)
        task.transition_to(TaskStatus.INTERRUPTED, outcome="interrupted")
    elif target is TaskStatus.CANCELLED:
        raise ValueError("not supported")
    return task


def test_parse_command_valid_variants() -> None:
    help_command = parse_command("/help")
    assert help_command.name == "help"
    assert help_command.args == ()
    assert help_command.raw_args == ""

    task_command = parse_command("  /TASK@SupervisorBot blender  fix  the bug  ")
    assert task_command.name == "task"
    assert task_command.args == ("blender", "fix", "the", "bug")
    assert task_command.raw_args == "blender  fix  the bug"

    multiline = parse_command("/task dotnet line one\nline two")
    assert multiline.name == "task"
    assert multiline.raw_args == "dotnet line one\nline two"


@pytest.mark.parametrize("text", [None, "", "   ", "hello", "/", "/   "])
def test_parse_command_rejects_invalid_text(text: str | None) -> None:
    with pytest.raises(CommandParseError):
        parse_command(text)


async def test_unauthorized_user_denied_before_any_action() -> None:
    stub = StubSupervisor()
    service = make_service(stub, allowed=[101])
    commands = [
        "/help",
        "/projects",
        "/task blender fix it",
        "/status task-1",
        "/cancel task-1",
    ]

    for command in commands:
        reply = await service.handle_message(999, command)
        assert reply.startswith("Unauthorized")
    reply_none = await service.handle_message(None, "/help")
    assert reply_none.startswith("Unauthorized")

    assert stub.list_projects_calls == 0
    assert stub.get_task_calls == []
    assert stub.submit_calls == []
    assert stub.cancel_calls == []


async def test_help_and_projects_commands() -> None:
    stub = StubSupervisor()
    service = make_service(stub)

    assert await service.handle_message(101, "/help") == HELP_TEXT
    assert await service.handle_message(101, "/projects") == (
        "Configured projects: blender, dotnet"
    )
    stub.projects = []
    assert await service.handle_message(101, "/projects") == "No projects configured."


async def test_task_command_submission_and_validation() -> None:
    stub = StubSupervisor()
    service = make_service(stub)

    reply = await service.handle_message(101, "/task blender fix the bug")
    assert "Task queued: task-created" in reply
    assert "Project: blender" in reply
    assert "Status: QUEUED" in reply
    assert stub.submit_calls == [("blender", 101, "fix the bug")]

    usage = await service.handle_message(101, "/task")
    assert usage.startswith("Usage: /task")
    usage_project = await service.handle_message(101, "/task blender")
    assert usage_project.startswith("Usage: /task")
    assert stub.submit_calls == [("blender", 101, "fix the bug")]


async def test_task_command_error_messages() -> None:
    stub = StubSupervisor()
    service = make_service(stub)

    stub.submit_error = UnknownProjectError("missing", ["blender", "dotnet"])
    unknown = await service.handle_message(101, "/task missing fix")
    assert "Unknown project 'missing'" in unknown
    assert "blender, dotnet" in unknown

    stub.submit_error = InvalidTaskError("Prompt must not be empty")
    invalid = await service.handle_message(101, "/task blender x")
    assert invalid == "Cannot submit task: Prompt must not be empty"

    stub.submit_error = TaskStoreError("db failed")
    persistence = await service.handle_message(101, "/task blender x")
    assert persistence == "Cannot submit task: task persistence failed."

    stub.submit_error = SupervisorStateError("not started")
    state = await service.handle_message(101, "/task blender x")
    assert state == "Supervisor unavailable: not started"


async def test_status_command_found_missing_and_usage() -> None:
    stub = StubSupervisor()
    service = make_service(stub)
    stub.tasks["task-ok"] = make_transitioned_task(
        TaskStatus.SUCCEEDED,
        task_id="task-ok",
    )
    stub.tasks["task-bad"] = make_transitioned_task(
        TaskStatus.FAILED,
        task_id="task-bad",
    )

    ok_reply = await service.handle_message(101, "/status task-ok")
    assert "Task: task-ok" in ok_reply
    assert "Project: blender" in ok_reply
    assert "Status: SUCCEEDED" in ok_reply
    assert "Outcome: succeeded" in ok_reply
    assert "assistant result" in ok_reply

    bad_reply = await service.handle_message(101, "/status task-bad")
    assert "Status: FAILED" in bad_reply
    assert "Error: failure detail" in bad_reply
    assert "assistant result" not in bad_reply

    assert await service.handle_message(101, "/status missing") == ("Task not found: missing")
    assert (await service.handle_message(101, "/status")).startswith("Usage: /status")
    assert (await service.handle_message(101, "/status a b")).startswith("Usage: /status")


async def test_cancel_command_results_and_errors() -> None:
    stub = StubSupervisor()
    service = make_service(stub)

    cancelled = make_transitioned_task(TaskStatus.QUEUED, task_id="task-q")
    cancelled.transition_to(TaskStatus.CANCELLED, outcome="cancelled")
    stub.cancel_result = cancelled
    reply_cancel = await service.handle_message(101, "/cancel task-q")
    assert reply_cancel == "Cancelled queued task task-q."

    interrupting = make_transitioned_task(TaskStatus.INTERRUPTING, task_id="task-r")
    stub.cancel_result = interrupting
    reply_interrupt = await service.handle_message(101, "/cancel task-r")
    assert reply_interrupt == "Interrupt requested for task task-r. Status: INTERRUPTING."

    stub.cancel_result = TaskStateError("Task task-d is already terminal (SUCCEEDED)")
    terminal = await service.handle_message(101, "/cancel task-d")
    assert terminal.startswith("Cannot cancel task:")

    stub.cancel_result = InterruptRequestError("task-r", "no active execution")
    interrupt_failed = await service.handle_message(101, "/cancel task-r")
    assert interrupt_failed.startswith("Interrupt request failed:")

    stub.cancel_result = TaskNotFoundError("missing")
    missing = await service.handle_message(101, "/cancel missing")
    assert missing == "Task not found: missing"

    stub.cancel_result = None
    for command in ("/cancel", "/cancel a b"):
        usage = await service.handle_message(101, command)
        assert usage.startswith("Usage: /cancel")


async def test_unknown_and_invalid_commands() -> None:
    stub = StubSupervisor()
    service = make_service(stub)

    unknown = await service.handle_message(101, "/bogus")
    assert "Unknown command '/bogus'" in unknown
    invalid = await service.handle_message(101, "not a command")
    assert invalid.startswith("Invalid command:")


def test_task_formatting_helpers() -> None:
    task = make_transitioned_task(TaskStatus.FAILED, task_id="task-format")
    status = format_task_status(task)
    notification = format_task_notification(task)
    assert "task-format" in status
    assert "blender" in status
    assert "FAILED" in status
    assert "failure detail" in status
    assert "task-format" in notification
    assert "FAILED" in notification
    assert "failure detail" in notification


async def test_command_service_redacts_failure_secrets(tmp_path: Path) -> None:
    password = "command-secret-password"
    project = make_project(password=password, username="opencode")
    fake = FakeOpenCodeClient()
    fake.prompt_errors.append(RuntimeError(f"boom {password}"))
    store = make_store(str(tmp_path / "tasks.db"))
    supervisor = Supervisor(
        [project],
        store,
        client_factory=lambda _project: fake,
        reconnect_delay=0.01,
    )
    service = CommandService(supervisor, TelegramAuthorization([101]))

    async with supervisor:
        queued = await service.handle_message(101, "/task blender do work")
        assert "Task queued:" in queued
        tasks = supervisor.list_tasks()
        assert len(tasks) == 1
        task_id = tasks[0].id
        await supervisor.wait_for_task(task_id, timeout=2.0)
        status = await service.handle_message(101, f"/status {task_id}")
        final_task = supervisor.get_task(task_id)
        assert final_task is not None
        notification = format_task_notification(final_task)

    assert password not in status
    assert "***" in status
    assert password not in notification
