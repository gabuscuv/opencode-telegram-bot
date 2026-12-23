"""Supervisor core: per-project queues, dispatch, monitoring, and recovery."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

from telegram_supervisor.config import ProjectConfig, Settings
from telegram_supervisor.diagnostics import format_exception_summary
from telegram_supervisor.models import Task, TaskStatus
from telegram_supervisor.opencode_client import HttpOpenCodeClient, OpenCodeClient
from telegram_supervisor.opencode_models import (
    OpenCodeEvent,
    SessionInfo,
    SessionList,
    SessionMessages,
)
from telegram_supervisor.persistence import TaskStore, TaskStoreError
from telegram_supervisor.session_history import analyze_messages, format_completion_details
from telegram_supervisor.session_state import (
    SessionOverview,
    resolve_session_activity,
)

logger = logging.getLogger(__name__)

TaskChangeCallback = Callable[[Task], Awaitable[None] | None]
ClientFactory = Callable[[ProjectConfig], OpenCodeClient]


class SupervisorError(Exception):
    """Base exception for supervisor API errors."""


class SupervisorStateError(SupervisorError):
    """Raised when an operation is invalid for the supervisor lifecycle state."""


class UnknownProjectError(SupervisorError):
    """Raised when submitting to an unconfigured project."""

    def __init__(self, project_id: str, available_projects: Sequence[str]) -> None:
        self.project_id = project_id
        self.available_projects = tuple(available_projects)
        available = ", ".join(self.available_projects) or "(none)"
        super().__init__(f"Unknown project {project_id!r}. Available projects: {available}")


class InvalidTaskError(SupervisorError):
    """Raised when task input is invalid."""


class TaskNotFoundError(SupervisorError):
    """Raised when a task ID does not exist."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"Task not found: {task_id}")


class TaskStateError(SupervisorError):
    """Raised when an action is not valid for the task's current state."""


class InterruptRequestError(SupervisorError):
    """Raised when an interrupt request is rejected or fails."""

    def __init__(self, task_id: str, reason: str) -> None:
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"Could not interrupt task {task_id}: {reason}")


@dataclass(frozen=True, slots=True)
class ProjectStatus:
    """Point-in-time view of a configured project's availability and queue."""

    project_id: str
    reachable: bool
    version: str | None
    error: str | None
    active_task_id: str | None
    active_status: TaskStatus | None
    queued_tasks: int


class Supervisor:
    """Async supervisor with one FIFO execution queue and active slot per project."""

    def __init__(
        self,
        projects: Sequence[ProjectConfig] | Settings,
        store: TaskStore,
        *,
        client_factory: ClientFactory | None = None,
        on_task_change: TaskChangeCallback | None = None,
        reconnect_delay: float = 0.5,
    ) -> None:
        project_list = (
            list(projects.opencode_projects) if isinstance(projects, Settings) else list(projects)
        )
        project_ids = [project.id for project in project_list]
        if len(set(project_ids)) != len(project_ids):
            raise ValueError("project IDs must be unique")
        if reconnect_delay < 0:
            raise ValueError("reconnect_delay must be non-negative")

        self._projects = {project.id: project for project in project_list}
        self._project_order = project_ids
        self._store = store
        self._client_factory: ClientFactory = client_factory or (
            lambda project: HttpOpenCodeClient(project)
        )
        self._on_task_change = on_task_change
        self._reconnect_delay = reconnect_delay
        self._secrets = tuple(
            project.password.get_secret_value()
            for project in project_list
            if project.password is not None
        )

        self._tasks: dict[str, Task] = {}
        self._terminal_events: dict[str, asyncio.Event] = {}
        self._clients: dict[str, OpenCodeClient] = {}
        self._queues: dict[str, deque[str]] = {}
        self._wakeups: dict[str, asyncio.Event] = {}
        self._recovered_active: dict[str, str | None] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._started = False
        self._shutdown = False
        self._closed = False

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.shutdown()

    def set_task_change_callback(self, callback: TaskChangeCallback | None) -> None:
        self._on_task_change = callback

    def list_projects(self) -> list[str]:
        """Return configured project IDs in configuration order."""

        return list(self._project_order)

    def get_task(self, task_id: str) -> Task | None:
        task = self._tasks.get(task_id)
        return task.model_copy(deep=True) if task is not None else None

    def get_task_by_session(self, session_id: str) -> Task | None:
        """Return the supervisor task associated with a session, if any."""

        matches = [task for task in self._tasks.values() if task.session_id == session_id]
        if not matches:
            return None
        matches.sort(key=lambda task: (task.created_at, task.id))
        return matches[-1].model_copy(deep=True)

    async def project_statuses(self) -> list[ProjectStatus]:
        """Probe configured OpenCode instances and report queue state per project."""

        self._ensure_started()

        async def probe(project_id: str) -> ProjectStatus:
            client = self._clients[project_id]
            reachable = False
            version: str | None = None
            error: str | None = None
            try:
                info = await client.get_server_info()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = self._safe_error_text(exc)
                logger.warning(
                    "project.probe.failed project=%s operation=get_server_info error=%s",
                    project_id,
                    error,
                )
            else:
                reachable = True
                version = info.version
                logger.debug(
                    "project.probe.ok project=%s version=%s",
                    project_id,
                    version,
                )

            project_tasks = [task for task in self._tasks.values() if task.project_id == project_id]
            active = next(
                (
                    task
                    for task in sorted(project_tasks, key=lambda item: item.created_at)
                    if task.status
                    in (
                        TaskStatus.DISPATCHING,
                        TaskStatus.RUNNING,
                        TaskStatus.INTERRUPTING,
                    )
                ),
                None,
            )
            queued = sum(1 for task in project_tasks if task.status is TaskStatus.QUEUED)
            return ProjectStatus(
                project_id=project_id,
                reachable=reachable,
                version=version,
                error=error,
                active_task_id=active.id if active is not None else None,
                active_status=active.status if active is not None else None,
                queued_tasks=queued,
            )

        return list(
            await asyncio.gather(*(probe(project_id) for project_id in self._project_order))
        )

    def _ensure_known_project(self, project_id: str) -> ProjectConfig:
        project = self._projects.get(project_id)
        if project is None:
            raise UnknownProjectError(project_id, self._project_order)
        return project

    async def get_active_sessions(self, project_id: str) -> dict[str, str]:
        """Return active OpenCode sessions for a project as session ID -> status type."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        client = self._clients[project_id]
        active, error = await self._load_active_sessions(project_id, client)
        if active is None:
            if error:
                raise SupervisorError(
                    f"Could not retrieve active sessions for project {project_id!r}: {error}"
                )
            raise SupervisorError(
                f"Active-session status is unavailable for project {project_id!r}"
            )
        return active

    async def _load_active_sessions(
        self,
        project_id: str,
        client: OpenCodeClient,
    ) -> tuple[dict[str, str] | None, str | None]:
        getter = getattr(client, "get_active_sessions", None)
        if not callable(getter):
            return None, "OpenCode client does not expose active-session status"
        try:
            active = await getter()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            detail = self._safe_error_text(exc)
            logger.warning(
                "session.active.failed project=%s operation=get_active_sessions error=%s",
                project_id,
                detail,
            )
            return None, detail
        if not isinstance(active, dict):
            logger.warning(
                "session.active.invalid project=%s actual_type=%s",
                project_id,
                type(active).__name__,
            )
            return None, "Active-session response had an unexpected format"
        return {str(session_id): str(status) for session_id, status in active.items()}, None

    async def _build_session_overview(
        self,
        project_id: str,
        client: OpenCodeClient,
        session: SessionInfo,
        *,
        active_sessions: dict[str, str] | None,
        active_error: str | None,
        include_latest_message: bool,
    ) -> SessionOverview:
        activity = resolve_session_activity(
            session,
            active_sessions=active_sessions,
            active_query_error=active_error,
        )
        latest_message = None
        latest_message_error = None
        if include_latest_message:
            try:
                messages = await client.get_messages(session.id, limit=1, order="desc")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                latest_message_error = "Session messages could not be retrieved or parsed"
                logger.warning(
                    "session.latest_message.failed project=%s session=%s error=%s",
                    project_id,
                    session.id,
                    self._safe_error_text(exc),
                )
            else:
                if messages.data:
                    latest_message = messages.data[0]
        return SessionOverview(
            project_id=project_id,
            session=session,
            activity=activity,
            latest_message=latest_message,
            latest_message_error=latest_message_error,
        )

    async def get_session_overview(
        self,
        project_id: str,
        session_id: str,
        *,
        include_latest_message: bool = True,
    ) -> SessionOverview:
        """Retrieve one session with separate activity and latest-message metadata."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        client = self._clients[project_id]
        session = await client.get_session(session_id)
        active_sessions, active_error = await self._load_active_sessions(project_id, client)
        return await self._build_session_overview(
            project_id,
            client,
            session,
            active_sessions=active_sessions,
            active_error=active_error,
            include_latest_message=include_latest_message,
        )

    async def inspect_sessions(
        self,
        project_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = "desc",
        search: str | None = None,
        include_latest_message: bool = True,
    ) -> list[SessionOverview]:
        """List sessions with execution activity and optional latest-message data."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        client = self._clients[project_id]
        logger.info(
            "session.inspect project=%s limit=%s order=%s search=%s",
            project_id,
            limit,
            order,
            "set" if search else "none",
        )
        page = await client.list_sessions(limit=limit, order=order, search=search)
        if not page.data:
            return []
        active_sessions, active_error = await self._load_active_sessions(project_id, client)
        semaphore = asyncio.Semaphore(5)

        async def build(session: SessionInfo) -> SessionOverview:
            async with semaphore:
                return await self._build_session_overview(
                    project_id,
                    client,
                    session,
                    active_sessions=active_sessions,
                    active_error=active_error,
                    include_latest_message=include_latest_message,
                )

        return list(await asyncio.gather(*(build(session) for session in page.data)))

    async def list_sessions(
        self,
        project_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = "desc",
        search: str | None = None,
    ) -> SessionList:
        """List sessions from the OpenCode instance configured for a project."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        client = self._clients[project_id]
        logger.info(
            "session.list project=%s limit=%s order=%s search=%s",
            project_id,
            limit,
            order,
            "set" if search else "none",
        )
        return await client.list_sessions(limit=limit, order=order, search=search)

    async def get_session(self, project_id: str, session_id: str) -> SessionInfo:
        """Retrieve session metadata from the configured project's instance."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        logger.info("session.get project=%s session=%s", project_id, session_id)
        return await self._clients[project_id].get_session(session_id)

    async def get_messages(
        self,
        project_id: str,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        message_type: str | None = None,
        cursor: str | None = None,
    ) -> SessionMessages:
        """Retrieve messages for a session from the configured project's instance."""

        self._ensure_started()
        self._ensure_known_project(project_id)
        logger.info(
            "session.history project=%s session=%s limit=%s order=%s type=%s",
            project_id,
            session_id,
            limit,
            order,
            message_type or "all",
        )
        return await self._clients[project_id].get_messages(
            session_id,
            limit=limit,
            order=order,
            message_type=message_type,
            cursor=cursor,
        )

    def list_tasks(
        self,
        *,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[Task]:
        self._ensure_open_store()
        return self._store.list_tasks(status=status, project_id=project_id)

    async def wait_for_task(self, task_id: str, timeout: float | None = None) -> Task:
        """Wait until the task reaches a terminal state.

        Raises :class:`TimeoutError` if ``timeout`` expires first.
        """

        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task.is_terminal:
            return task.model_copy(deep=True)
        event = self._terminal_events.setdefault(task_id, asyncio.Event())
        if event.is_set():
            return task.model_copy(deep=True)
        if timeout is None:
            await event.wait()
        else:
            async with asyncio.timeout(timeout):
                await event.wait()
        refreshed = self._tasks.get(task_id)
        if refreshed is None:
            raise TaskNotFoundError(task_id)
        return refreshed.model_copy(deep=True)

    def _ensure_started(self) -> None:
        if self._shutdown or self._closed:
            raise SupervisorStateError("Supervisor has been shut down")
        if not self._started:
            raise SupervisorStateError("Supervisor is not started")

    def _ensure_open_store(self) -> None:
        if self._shutdown or self._closed:
            raise SupervisorStateError("Supervisor has been shut down")
        if not self._started:
            raise SupervisorStateError("Supervisor is not started")

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "***")
        return text

    def redact_text(self, text: str) -> str:
        """Redact configured project secrets from diagnostic text."""

        return self._redact(text)

    def _safe_error_text(self, exc: BaseException) -> str:
        return self._redact(format_exception_summary(exc, secrets=self._secrets))

    async def _notify(self, task: Task) -> None:
        callback = self._on_task_change
        if callback is None:
            return
        try:
            result = callback(task.model_copy(deep=True))
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "task.callback.failed project=%s task=%s session=%s status=%s",
                task.project_id,
                task.id,
                task.session_id,
                task.status.value,
            )

    def _mark_terminal_event(self, task: Task) -> None:
        if task.is_terminal:
            event = self._terminal_events.get(task.id)
            if event is not None:
                event.set()

    async def _persist_notify(self, task: Task) -> None:
        self._store.upsert(task)
        await self._notify(task)
        self._mark_terminal_event(task)

    async def _transition_and_persist(
        self,
        task: Task,
        status: TaskStatus,
        **kwargs: Any,
    ) -> None:
        task.transition_to(status, **kwargs)
        await self._persist_notify(task)

    async def start(self) -> None:
        """Initialize persistence/clients, recover tasks, and start project workers."""

        if self._shutdown or self._closed:
            raise SupervisorStateError("Supervisor has been shut down")
        if self._started:
            return

        self._store.initialize()
        for project_id in self._project_order:
            self._clients[project_id] = self._client_factory(self._projects[project_id])
            self._queues[project_id] = deque()
            self._wakeups[project_id] = asyncio.Event()
            self._recovered_active[project_id] = None

        persisted = self._store.list_tasks()
        for task in persisted:
            self._tasks[task.id] = task
            event = self._terminal_events.setdefault(task.id, asyncio.Event())
            if task.is_terminal:
                event.set()

        non_terminal = sorted(
            (task for task in self._tasks.values() if not task.is_terminal),
            key=lambda task: (task.created_at, task.id),
        )
        for task in non_terminal:
            project = self._projects.get(task.project_id)
            if project is None:
                await self._finalize_unknown_project(task)
                continue
            if task.status is TaskStatus.QUEUED:
                queue = self._queues[task.project_id]
                if task.id not in queue:
                    queue.append(task.id)
            elif task.status is TaskStatus.DISPATCHING or task.status in (
                TaskStatus.RUNNING,
                TaskStatus.INTERRUPTING,
            ):
                await self._recover_task_on_start(task)

        for project_id in self._project_order:
            worker = asyncio.create_task(
                self._project_worker(project_id),
                name=f"supervisor-worker-{project_id}",
            )
            self._workers[project_id] = worker
        self._started = True
        logger.info(
            "supervisor.started projects=%s recovered_tasks=%s",
            ",".join(self._project_order),
            len(self._tasks),
        )

    async def shutdown(self) -> None:
        """Cancel workers, close clients/store, and leave persisted active tasks intact."""

        if self._closed:
            return
        logger.info("supervisor.shutdown.begin projects=%s", ",".join(self._project_order))
        self._shutdown = True
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)

        for client in list(self._clients.values()):
            await self._close_client(client)
        self._clients.clear()

        try:
            self._store.close()
        except TaskStoreError as exc:
            logger.warning("supervisor.store.close_failed error=%s", self._safe_error_text(exc))
        self._closed = True
        logger.info("supervisor.shutdown.complete")

    async def submit_task(
        self,
        project_id: str,
        requester_telegram_id: int,
        prompt: str,
    ) -> Task:
        """Create and enqueue a user-requested task for a configured project."""

        self._ensure_started()
        if project_id not in self._projects:
            raise UnknownProjectError(project_id, self._project_order)
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidTaskError("Prompt must not be empty")
        if (
            isinstance(requester_telegram_id, bool)
            or not isinstance(requester_telegram_id, int)
            or requester_telegram_id <= 0
        ):
            raise InvalidTaskError("Requester Telegram ID must be a positive integer")

        task = Task.create(
            project_id=project_id,
            requester_telegram_id=requester_telegram_id,
            prompt=prompt,
        )
        if task.id in self._tasks or self._store.get(task.id) is not None:
            raise InvalidTaskError(f"Duplicate task ID: {task.id}")

        self._store.upsert(task)
        self._tasks[task.id] = task
        self._terminal_events[task.id] = asyncio.Event()
        self._queues[project_id].append(task.id)
        self._wakeups[project_id].set()
        logger.info(
            "task.submitted project=%s task=%s requester=%s prompt_chars=%s status=%s",
            task.project_id,
            task.id,
            task.requester_telegram_id,
            len(task.prompt),
            task.status.value,
        )
        await self._notify(task)
        return task.model_copy(deep=True)

    async def cancel_task(self, task_id: str) -> Task:
        """Cancel a queued task or request interruption of a running task."""

        self._ensure_started()
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task.is_terminal:
            raise TaskStateError(f"Task {task_id} is already terminal ({task.status.value})")
        if task.status is TaskStatus.QUEUED:
            queue = self._queues.get(task.project_id)
            if queue is not None and task.id in queue:
                queue.remove(task.id)
            await self._transition_and_persist(
                task,
                TaskStatus.CANCELLED,
                outcome="cancelled",
            )
            logger.info(
                "task.cancelled project=%s task=%s session=%s",
                task.project_id,
                task.id,
                task.session_id,
            )
            return task.model_copy(deep=True)
        if task.status is TaskStatus.RUNNING:
            return await self.request_interrupt(task_id)
        if task.status is TaskStatus.DISPATCHING:
            raise TaskStateError(
                "Cannot cancel a task while it is dispatching; wait until it is running"
            )
        if task.status is TaskStatus.INTERRUPTING:
            return task.model_copy(deep=True)
        raise TaskStateError(f"Task {task_id} cannot be cancelled in state {task.status.value}")

    async def request_interrupt(self, task_id: str) -> Task:
        """Request interruption of a running task.

        Returns promptly after the OpenCode interrupt response is processed.
        Confirmation of the terminal ``INTERRUPTED`` state is performed by the
        execution monitor. If OpenCode rejects the interrupt or communication
        fails, the task reverts to ``RUNNING`` and :class:`InterruptRequestError`
        is raised.
        """

        self._ensure_started()
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task.is_terminal:
            raise TaskStateError(f"Task {task_id} is already terminal ({task.status.value})")
        if task.status is TaskStatus.INTERRUPTING:
            return task.model_copy(deep=True)
        if task.status is TaskStatus.QUEUED:
            raise TaskStateError(f"Task {task_id} is queued; cancel it instead of interrupting")
        if task.status is TaskStatus.DISPATCHING:
            raise TaskStateError(
                "Cannot interrupt a task while it is dispatching; wait until it is running"
            )
        if task.status is not TaskStatus.RUNNING:
            raise TaskStateError(
                f"Task {task_id} cannot be interrupted in state {task.status.value}"
            )
        if task.session_id is None:
            raise TaskStateError(f"Task {task_id} has no active session to interrupt")

        await self._transition_and_persist(task, TaskStatus.INTERRUPTING)
        client = self._clients[task.project_id]
        try:
            interrupted = await client.interrupt(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if task.is_terminal:
                return task.model_copy(deep=True)
            if task.status is TaskStatus.INTERRUPTING:
                await self._transition_and_persist(task, TaskStatus.RUNNING)
            raise InterruptRequestError(task_id, self._safe_error_text(exc)) from exc

        if task.is_terminal:
            return task.model_copy(deep=True)
        if not interrupted:
            if task.status is TaskStatus.INTERRUPTING:
                await self._transition_and_persist(task, TaskStatus.RUNNING)
            raise InterruptRequestError(
                task_id, "OpenCode reported no active execution to interrupt"
            )
        logger.info(
            "task.interrupt_requested project=%s task=%s session=%s",
            task.project_id,
            task.id,
            task.session_id,
        )
        return task.model_copy(deep=True)

    async def _finalize_unknown_project(self, task: Task) -> None:
        error = f"Project {task.project_id!r} is no longer configured"
        if task.status is TaskStatus.QUEUED:
            task.transition_to(
                TaskStatus.CANCELLED,
                outcome="cancelled",
                error=self._redact(error),
            )
        else:
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error=error,
                failure_stage="configuration",
            )
            return
        await self._persist_notify(task)

    async def _recover_task_on_start(self, task: Task) -> None:
        project = self._projects[task.project_id]
        client = self._clients[task.project_id]
        action = await self._recover_once(project, client, task)
        if task.is_terminal or action == "terminal":
            return
        existing = self._recovered_active.get(task.project_id)
        if existing is not None and existing != task.id:
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error=(
                    "Multiple active tasks were persisted for this project; "
                    "refusing unsafe dispatch"
                ),
                failure_stage="recovery",
            )
            return
        self._recovered_active[task.project_id] = task.id

    async def _recover_once(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
    ) -> str:
        if task.session_id is None:
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error="Outcome unknown after restart: task has no recorded OpenCode session",
                failure_stage="recovery",
            )
            return "terminal"

        try:
            session = await client.get_session(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "task.recovery.get_session_failed project=%s task=%s session=%s error=%s",
                task.project_id,
                task.id,
                task.session_id,
                self._safe_error_text(exc),
            )
            return "retry"

        if session.outcome is not None:
            await self._finalize_outcome(project, client, task, session.outcome)
            return "terminal"

        if task.status is TaskStatus.DISPATCHING:
            active_sessions, active_error = await self._load_active_sessions(project.id, client)
            if active_sessions is None:
                logger.warning(
                    "task.recovery.session_state_unknown project=%s task=%s session=%s "
                    "operation=active_sessions error=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                    active_error or "unavailable",
                )
                return "retry"
            if task.session_id in active_sessions:
                await self._transition_and_persist(task, TaskStatus.RUNNING)
                logger.info(
                    "task.recovery.detected_running project=%s task=%s session=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                )
                return "monitor"
            try:
                messages = await client.get_messages(task.session_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "task.recovery.get_messages_failed project=%s task=%s session=%s error=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                    self._safe_error_text(exc),
                )
                return "retry"
            idle = messages.latest_idle
            if idle is not None:
                await self._finalize_outcome(project, client, task, idle.outcome)
                return "terminal"
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error=(
                    "Outcome unknown after restart: session is not active and did not "
                    "record a terminal outcome after dispatch"
                ),
                failure_stage="recovery",
            )
            return "terminal"

        if task.status is TaskStatus.RUNNING:
            active_sessions, active_error = await self._load_active_sessions(project.id, client)
            if active_sessions is None:
                logger.warning(
                    "task.recovery.session_state_unknown project=%s task=%s session=%s "
                    "operation=active_sessions error=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                    active_error or "unavailable",
                )
                return "retry"
            if task.session_id not in active_sessions:
                try:
                    messages = await client.get_messages(task.session_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "task.recovery.get_messages_failed project=%s task=%s session=%s error=%s",
                        task.project_id,
                        task.id,
                        task.session_id,
                        self._safe_error_text(exc),
                    )
                    return "retry"
                idle = messages.latest_idle
                if idle is not None:
                    await self._finalize_outcome(project, client, task, idle.outcome)
                    return "terminal"
                logger.info(
                    "task.recovery.session_not_active_holding project=%s task=%s session=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                )
            return "monitor"

        if task.status is TaskStatus.INTERRUPTING:
            try:
                interrupted = await client.interrupt(task.session_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "task.recovery.interrupt_failed project=%s task=%s session=%s error=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                    self._safe_error_text(exc),
                )
                return "retry"
            if not interrupted:
                return "retry"
            try:
                session = await client.get_session(task.session_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "task.recovery.reconcile_failed project=%s task=%s session=%s error=%s",
                    task.project_id,
                    task.id,
                    task.session_id,
                    self._safe_error_text(exc),
                )
                return "retry"
            if session.outcome is not None:
                await self._finalize_outcome(project, client, task, session.outcome)
                return "terminal"
            return "monitor"

        return "monitor"

    async def _run_recovered_active(self, project_id: str, task: Task) -> None:
        project = self._projects[project_id]
        client = self._clients[project_id]
        while not task.is_terminal and not self._shutdown:
            action = await self._recover_once(project, client, task)
            if task.is_terminal or action == "terminal":
                return
            if action == "monitor":
                await self._monitor_until_terminal(
                    project,
                    client,
                    task,
                    stream=None,
                    pending_events=[],
                )
                return
            await asyncio.sleep(self._reconnect_delay)

    async def _project_worker(self, project_id: str) -> None:
        queue = self._queues[project_id]
        wakeup = self._wakeups[project_id]
        while not self._shutdown:
            recovered_id = self._recovered_active.get(project_id)
            if recovered_id is not None:
                self._recovered_active[project_id] = None
                task = self._tasks.get(recovered_id)
                if task is not None and not task.is_terminal:
                    try:
                        await self._run_recovered_active(project_id, task)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.error(
                            "supervisor.worker.unexpected project=%s task=%s session=%s error=%s",
                            project_id,
                            task.id,
                            task.session_id,
                            self._safe_error_text(exc),
                            exc_info=exc,
                        )
                        await self._handle_unexpected_task_error(task, exc)
                continue

            wakeup.clear()
            if not queue:
                await wakeup.wait()
                continue

            task_id = queue.popleft()
            task = self._tasks.get(task_id)
            if task is None or task.status is not TaskStatus.QUEUED:
                continue
            try:
                await self._dispatch_task(project_id, task)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "supervisor.dispatch.unexpected project=%s task=%s session=%s error=%s",
                    project_id,
                    task.id,
                    task.session_id,
                    self._safe_error_text(exc),
                    exc_info=exc,
                )
                await self._handle_unexpected_task_error(task, exc)

    async def _handle_unexpected_task_error(
        self,
        task: Task,
        exc: BaseException,
    ) -> None:
        if task.is_terminal:
            return
        error = f"Unexpected supervisor error: {self._safe_error_text(exc)}"
        try:
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error=error,
                failure_stage="unexpected",
            )
        except Exception as finalize_exc:
            logger.error(
                "task.finalize.failed project=%s task=%s session=%s error=%s",
                task.project_id,
                task.id,
                task.session_id,
                self._safe_error_text(finalize_exc),
                exc_info=finalize_exc,
            )

    async def _dispatch_task(self, project_id: str, task: Task) -> None:
        project = self._projects[project_id]
        client = self._clients[project_id]
        logger.info(
            "task.dispatch.begin project=%s task=%s session=%s",
            project_id,
            task.id,
            task.session_id,
        )
        await self._transition_and_persist(task, TaskStatus.DISPATCHING)

        try:
            session = await client.create_session(title=f"Supervisor task {task.id}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._fail_task(
                task,
                f"Session creation failed: {self._safe_error_text(exc)}",
                failure_stage="session_creation",
            )
            return

        try:
            task.attach_session(session.id)
        except ValueError as exc:
            await self._fail_task(
                task,
                f"Session creation failed: {self._safe_error_text(exc)}",
                failure_stage="session_creation",
            )
            return
        self._store.upsert(task)
        logger.info(
            "task.session_created project=%s task=%s session=%s",
            project_id,
            task.id,
            session.id,
        )

        stream, pending, stream_error = await self._connect_stream(project, client, task)
        if stream is None:
            await self._fail_task(
                task,
                f"Event subscription failed: {stream_error or 'unknown error'}",
                failure_stage="event_subscription",
            )
            return

        try:
            await client.send_prompt(session.id, task.prompt)
        except asyncio.CancelledError:
            await self._close_stream(stream)
            raise
        except Exception as exc:
            await self._close_stream(stream)
            await self._fail_task(
                task,
                f"Prompt submission failed: {self._safe_error_text(exc)}",
                failure_stage="prompt_submission",
            )
            return

        logger.info(
            "task.prompt_accepted project=%s task=%s session=%s",
            project_id,
            task.id,
            session.id,
        )
        await self._monitor_until_terminal(
            project,
            client,
            task,
            stream=stream,
            pending_events=pending,
        )

    async def _connect_stream(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
    ) -> tuple[AsyncIterator[OpenCodeEvent] | None, list[OpenCodeEvent], str | None]:
        stream: AsyncIterator[OpenCodeEvent] | None = None
        try:
            stream = client.subscribe_events()
            async with asyncio.timeout(project.request_timeout_seconds):
                first = await anext(stream)
        except asyncio.CancelledError:
            if stream is not None:
                await self._close_stream(stream)
            raise
        except Exception as exc:
            if stream is not None:
                await self._close_stream(stream)
            return None, [], self._safe_error_text(exc)

        pending = [] if first.type == "server.connected" else [first]
        return stream, pending, None

    async def _monitor_until_terminal(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
        *,
        stream: AsyncIterator[OpenCodeEvent] | None,
        pending_events: list[OpenCodeEvent],
    ) -> None:
        pending = list(pending_events)
        try:
            while not task.is_terminal and not self._shutdown:
                if stream is None:
                    stream, ready, stream_error = await self._connect_stream(project, client, task)
                    if stream is None:
                        logger.warning(
                            "task.event_stream.reconnect_failed project=%s task=%s "
                            "session=%s error=%s",
                            project.id,
                            task.id,
                            task.session_id,
                            stream_error,
                        )
                        if await self._resolve_reconciliation(project, client, task):
                            return
                        await asyncio.sleep(self._reconnect_delay)
                        continue
                    pending.extend(ready)

                try:
                    event = pending.pop(0) if pending else await anext(stream)
                except StopAsyncIteration:
                    await self._close_stream(stream)
                    stream = None
                    if await self._resolve_reconciliation(project, client, task):
                        return
                    await asyncio.sleep(self._reconnect_delay)
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "task.event_stream.error project=%s task=%s session=%s error=%s",
                        project.id,
                        task.id,
                        task.session_id,
                        self._safe_error_text(exc),
                    )
                    await self._close_stream(stream)
                    stream = None
                    if await self._resolve_reconciliation(project, client, task):
                        return
                    await asyncio.sleep(self._reconnect_delay)
                    continue

                if await self._handle_event(project, client, task, event):
                    return
                if (
                    event.type == "session.idle"
                    and not task.is_terminal
                    and await self._resolve_reconciliation(project, client, task)
                ):
                    return
        finally:
            if stream is not None:
                await self._close_stream(stream)

    async def _resolve_reconciliation(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
    ) -> bool:
        """Retry reconciliation on communication errors; return True if terminal."""

        while not task.is_terminal and not self._shutdown:
            resolution = await self._try_reconcile(project, client, task)
            if resolution == "terminal":
                return True
            if resolution == "active":
                return False
            await asyncio.sleep(self._reconnect_delay)
        return task.is_terminal

    async def _close_stream(self, stream: AsyncIterator[OpenCodeEvent]) -> None:
        aclose = getattr(stream, "aclose", None)
        if not callable(aclose):
            return
        try:
            result = aclose()
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "task.event_stream.close_failed error=%s",
                self._safe_error_text(exc),
            )

    async def _close_client(self, client: OpenCodeClient) -> None:
        aclose = getattr(client, "aclose", None)
        if not callable(aclose):
            return
        try:
            result = aclose()
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "opencode.client.close_failed error=%s",
                self._safe_error_text(exc),
            )

    async def _try_reconcile(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
    ) -> str:
        """Reconcile task state; return terminal/active/error."""

        if task.is_terminal:
            return "terminal"
        if task.session_id is None:
            return "error"
        try:
            session = await client.get_session(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "task.reconcile.get_session_failed project=%s task=%s session=%s error=%s",
                project.id,
                task.id,
                task.session_id,
                self._safe_error_text(exc),
            )
            return "error"
        if session.outcome is not None:
            await self._finalize_outcome(project, client, task, session.outcome)
            return "terminal" if task.is_terminal else "active"

        active_sessions, active_error = await self._load_active_sessions(project.id, client)
        if active_sessions is None:
            logger.warning(
                "task.reconcile.session_state_unknown project=%s task=%s session=%s "
                "operation=active_sessions error=%s",
                project.id,
                task.id,
                task.session_id,
                active_error or "unavailable",
            )
            return "error"
        if task.session_id in active_sessions:
            try:
                await client.get_messages(task.session_id, limit=1, order="desc")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "task.reconcile.latest_message_failed project=%s task=%s session=%s error=%s",
                    project.id,
                    task.id,
                    task.session_id,
                    self._safe_error_text(exc),
                )
            return "active"

        try:
            messages = await client.get_messages(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "task.reconcile.get_messages_failed project=%s task=%s session=%s error=%s",
                project.id,
                task.id,
                task.session_id,
                self._safe_error_text(exc),
            )
            return "error"
        idle = messages.latest_idle
        if idle is None:
            return "active"
        error_hint = None
        if idle.outcome == "failed" and idle.error is not None:
            error_hint = self._format_structured_error(
                {"type": idle.error.type, "message": idle.error.message}
            )
        await self._finalize_outcome(
            project,
            client,
            task,
            idle.outcome,
            error_hint=error_hint,
        )
        return "terminal" if task.is_terminal else "active"

    async def _handle_event(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
        event: OpenCodeEvent,
    ) -> bool:
        if event.session_id != task.session_id:
            return False
        if event.type == "session.execution.started":
            if task.status is TaskStatus.DISPATCHING:
                await self._transition_and_persist(task, TaskStatus.RUNNING)
            return False
        if event.type == "session.execution.succeeded":
            await self._finalize_outcome(project, client, task, "succeeded")
            return True
        if event.type == "session.execution.failed":
            error_text = self._format_structured_error(event.error) or "Execution failed"
            await self._finalize_outcome(
                project,
                client,
                task,
                "failed",
                error_hint=error_text,
            )
            return True
        if event.type == "session.execution.interrupted":
            await self._finalize_outcome(project, client, task, "interrupted")
            return True
        return False

    @staticmethod
    def _format_structured_error(error: Mapping[str, Any] | None) -> str | None:
        if not isinstance(error, Mapping):
            return None
        error_type = error.get("type")
        message = error.get("message")
        if isinstance(error_type, str) and isinstance(message, str):
            return f"{error_type}: {message}" if error_type else message
        if isinstance(message, str) and message:
            return message
        if isinstance(error_type, str) and error_type:
            return error_type
        return None

    async def _fetch_success_details(
        self,
        client: OpenCodeClient,
        task: Task,
    ) -> tuple[str | None, str | None]:
        """Return ``(final_assistant_text, completion_details)`` for a succeeded task."""

        if task.session_id is None:
            return None, "Summary incomplete: no OpenCode session was recorded."
        try:
            messages = await client.get_messages(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Could not retrieve messages for task %s (project=%s session=%s): %s",
                task.id,
                task.project_id,
                task.session_id,
                self._safe_error_text(exc),
            )
            return (
                None,
                "Summary incomplete: session messages could not be retrieved or parsed "
                "from OpenCode.",
            )
        summary = analyze_messages(messages)
        report = format_completion_details(summary, include_fallback=True)
        return summary.final_response, report

    async def _fetch_assistant_result(
        self,
        client: OpenCodeClient,
        task: Task,
    ) -> str | None:
        result, _report = await self._fetch_success_details(client, task)
        return result

    async def _finalize_outcome(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        task: Task,
        outcome: str,
        *,
        error_hint: str | None = None,
    ) -> None:
        if task.is_terminal:
            return
        if outcome == "succeeded":
            result, completion_report = await self._fetch_success_details(client, task)
            await self._finalize_task(
                task,
                TaskStatus.SUCCEEDED,
                outcome="succeeded",
                result=result,
                completion_report=completion_report,
            )
            return
        if outcome == "failed":
            error_text = error_hint
            if error_text is None:
                error_text = await self._fetch_failure_error(client, task)
            await self._finalize_task(
                task,
                TaskStatus.FAILED,
                outcome="failed",
                error=error_text or "Execution failed",
                failure_stage="execution",
            )
            return
        if outcome == "interrupted":
            await self._finalize_task(
                task,
                TaskStatus.INTERRUPTED,
                outcome="interrupted",
            )
            return
        await self._finalize_task(
            task,
            TaskStatus.FAILED,
            outcome="failed",
            error=f"Unknown execution outcome: {outcome}",
            failure_stage="execution",
        )

    async def _fetch_failure_error(
        self,
        client: OpenCodeClient,
        task: Task,
    ) -> str | None:
        if task.session_id is None:
            return None
        try:
            messages = await client.get_messages(task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "task.failure_details.retrieve_failed project=%s task=%s session=%s error=%s",
                task.project_id,
                task.id,
                task.session_id,
                self._safe_error_text(exc),
            )
            return None
        idle = messages.latest_idle
        if idle is None or idle.error is None:
            return None
        return self._format_structured_error(
            {"type": idle.error.type, "message": idle.error.message}
        )

    async def _fail_task(
        self,
        task: Task,
        error: str,
        *,
        failure_stage: str | None = None,
    ) -> None:
        await self._finalize_task(
            task,
            TaskStatus.FAILED,
            outcome="failed",
            error=error,
            failure_stage=failure_stage,
        )

    async def _finalize_task(
        self,
        task: Task,
        target_status: TaskStatus,
        *,
        outcome: str | None = None,
        result: str | None = None,
        error: str | None = None,
        completion_report: str | None = None,
        failure_stage: str | None = None,
    ) -> None:
        if task.is_terminal:
            return
        safe_error = self._redact(error) if error is not None else None
        safe_result = self._redact(result) if result is not None else None
        safe_report = self._redact(completion_report) if completion_report is not None else None
        try:
            if target_status is TaskStatus.SUCCEEDED:
                if task.status in (TaskStatus.DISPATCHING, TaskStatus.INTERRUPTING):
                    task.transition_to(TaskStatus.RUNNING)
                if task.status is TaskStatus.RUNNING:
                    task.transition_to(
                        TaskStatus.SUCCEEDED,
                        outcome=outcome,
                        result=safe_result,
                        completion_report=safe_report,
                    )
            elif target_status is TaskStatus.FAILED:
                if task.status is TaskStatus.INTERRUPTING:
                    task.transition_to(TaskStatus.RUNNING)
                if task.status in (TaskStatus.DISPATCHING, TaskStatus.RUNNING):
                    task.transition_to(
                        TaskStatus.FAILED,
                        outcome=outcome,
                        error=safe_error or "Execution failed",
                        failure_stage=failure_stage or "execution",
                    )
            elif target_status is TaskStatus.INTERRUPTED:
                if task.status is TaskStatus.RUNNING:
                    task.transition_to(TaskStatus.INTERRUPTING)
                if task.status is TaskStatus.INTERRUPTING:
                    task.transition_to(
                        TaskStatus.INTERRUPTED,
                        outcome=outcome,
                    )
            else:
                logger.warning(
                    "Unsupported final task status %s for task %s",
                    target_status.value,
                    task.id,
                )
                return
        except Exception as exc:
            logger.warning(
                "task.transition.failed project=%s task=%s session=%s from=%s error=%s",
                task.project_id,
                task.id,
                task.session_id,
                task.status.value,
                self._safe_error_text(exc),
            )
            return
        if not task.is_terminal:
            return
        self._store.upsert(task)
        if task.status is TaskStatus.FAILED:
            logger.error(
                "task.finished project=%s task=%s session=%s status=%s stage=%s error=%s",
                task.project_id,
                task.id,
                task.session_id,
                task.status.value,
                task.failure_stage or "unknown",
                self._redact(task.error) if task.error else "none",
            )
        else:
            logger.info(
                "task.finished project=%s task=%s session=%s status=%s outcome=%s",
                task.project_id,
                task.id,
                task.session_id,
                task.status.value,
                task.outcome or "none",
            )
        await self._notify(task)
        self._mark_terminal_event(task)
