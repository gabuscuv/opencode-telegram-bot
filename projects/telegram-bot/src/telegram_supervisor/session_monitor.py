"""Independent OpenCode SSE monitor for proactive session notifications."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Self

from telegram_supervisor.config import ProjectConfig, Settings
from telegram_supervisor.diagnostics import (
    format_exception_summary,
    sanitize_diagnostic_text,
)
from telegram_supervisor.notification_state import (
    NotificationStateError,
    NotificationStateStore,
)
from telegram_supervisor.opencode_client import HttpOpenCodeClient, OpenCodeClient
from telegram_supervisor.opencode_models import OpenCodeEvent
from telegram_supervisor.session_history import analyze_messages

logger = logging.getLogger(__name__)

NotificationCallback = Callable[["SessionEventNotification"], Awaitable[None] | None]
TaskLookup = Callable[[str], object | None]
ClientFactory = Callable[[ProjectConfig], OpenCodeClient]

INTERESTING_EVENT_TYPES = (
    "session.created",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.idle",
)

_TERMINAL_OUTCOMES = {"succeeded", "failed", "interrupted"}
_FENCED_CODE_PATTERN = re.compile(r"```[\s\S]*?```")
_UNCLOSED_CODE_FENCE_PATTERN = re.compile(r"```[\s\S]*\Z")


def prepare_notification_summary(text: str, max_chars: int) -> str | None:
    """Return concise user-facing assistant text without fenced code blocks."""

    cleaned = _FENCED_CODE_PATTERN.sub("", text)
    cleaned = _UNCLOSED_CODE_FENCE_PATTERN.sub("", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    compact = "\n".join(lines).strip()
    if not compact:
        return None
    if len(compact) <= max_chars:
        return compact
    if max_chars <= 1:
        return "…"[:max_chars]
    return compact[: max_chars - 1].rstrip() + "…"


class SessionEventKind(StrEnum):
    SESSION_CREATED = "session.created"
    EXECUTION_STARTED = "session.execution.started"
    EXECUTION_SUCCEEDED = "session.execution.succeeded"
    EXECUTION_FAILED = "session.execution.failed"
    EXECUTION_INTERRUPTED = "session.execution.interrupted"


class SessionOrigin(StrEnum):
    SUPERVISOR_MANAGED = "Supervisor-managed"
    EXTERNAL_UNKNOWN = "External / origin unknown"


@dataclass(frozen=True, slots=True)
class SessionEventNotification:
    """Notification payload for a proactive OpenCode session/execution event."""

    kind: SessionEventKind
    project_id: str
    session_id: str
    session_title: str | None
    timestamp: float | None
    origin: SessionOrigin
    task_id: str | None = None
    event_id: str | None = None
    outcome: str | None = None
    error: str | None = None
    reason: str | None = None
    summary: str | None = None

    @property
    def is_supervisor_managed(self) -> bool:
        return self.origin is SessionOrigin.SUPERVISOR_MANAGED


class SessionEventMonitor:
    """Monitors OpenCode SSE events independently from Supervisor task dispatch."""

    def __init__(
        self,
        projects: Sequence[ProjectConfig] | Settings,
        *,
        state_store: NotificationStateStore | None = None,
        client_factory: ClientFactory | None = None,
        on_notification: NotificationCallback | None = None,
        task_lookup: TaskLookup | None = None,
        initial_backoff: float = 0.5,
        max_backoff: float = 30.0,
        backoff_jitter: float = 0.1,
        stable_connection_seconds: float = 30.0,
        baseline_session_limit: int = 50,
        include_completion_summary: bool = False,
        summary_max_chars: int = 500,
    ) -> None:
        project_list = (
            list(projects.opencode_projects) if isinstance(projects, Settings) else list(projects)
        )
        project_ids = [project.id for project in project_list]
        if len(set(project_ids)) != len(project_ids):
            raise ValueError("project IDs must be unique for session monitoring")
        if initial_backoff < 0 or max_backoff < 0:
            raise ValueError("backoff values must be non-negative")
        if max_backoff < initial_backoff:
            raise ValueError("max_backoff must be greater than or equal to initial_backoff")
        if not 0 <= backoff_jitter < 1:
            raise ValueError("backoff_jitter must be in [0, 1)")
        if baseline_session_limit < 1:
            raise ValueError("baseline_session_limit must be positive")
        if not isinstance(summary_max_chars, int) or summary_max_chars < 1:
            raise ValueError("summary_max_chars must be a positive integer")

        self._projects = {project.id: project for project in project_list}
        self._project_order = project_ids
        self._state_store = state_store or NotificationStateStore(":memory:")
        self._client_factory: ClientFactory = client_factory or (
            lambda project: HttpOpenCodeClient(project)
        )
        self._on_notification = on_notification
        self._task_lookup = task_lookup
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._backoff_jitter = backoff_jitter
        self._stable_connection_seconds = stable_connection_seconds
        self._baseline_session_limit = baseline_session_limit
        self._include_completion_summary = include_completion_summary
        self._summary_max_chars = summary_max_chars
        self._secrets = tuple(
            project.password.get_secret_value()
            for project in project_list
            if project.password is not None
        )

        self._clients: dict[str, OpenCodeClient] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stop_event = asyncio.Event()
        self._started = False
        self._stopped = False
        self._known_sessions: dict[str, set[str]] = {
            project_id: set() for project_id in project_ids
        }
        self._titles: dict[str, dict[str, str | None]] = {
            project_id: {} for project_id in project_ids
        }
        self._active_sessions: dict[str, set[str]] = {
            project_id: set() for project_id in project_ids
        }
        self._active_baseline_known: dict[str, bool] = {
            project_id: False for project_id in project_ids
        }
        self._memory_claims: set[tuple[str, str]] = set()
        self._ready_events: dict[str, asyncio.Event] = {
            project_id: asyncio.Event() for project_id in project_ids
        }

    @property
    def project_ids(self) -> tuple[str, ...]:
        return tuple(self._project_order)

    def set_notification_callback(self, callback: NotificationCallback | None) -> None:
        self._on_notification = callback

    def set_task_lookup(self, task_lookup: TaskLookup | None) -> None:
        self._task_lookup = task_lookup

    async def wait_until_ready(self, *, timeout: float | None = None) -> None:
        """Wait until every configured project completed its initial baseline."""

        async def wait_all() -> None:
            await asyncio.gather(
                *(self._ready_events[project_id].wait() for project_id in self._project_order)
            )

        if timeout is None:
            await wait_all()
        else:
            async with asyncio.timeout(timeout):
                await wait_all()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        if self._stopped:
            raise RuntimeError("Session event monitor has been stopped")
        if self._started:
            return
        try:
            self._state_store.initialize()
        except NotificationStateError as exc:
            logger.error("session.monitor.state_store.failed error=%s", exc)
            raise
        self._stop_event = asyncio.Event()
        for project_id in self._project_order:
            self._ready_events[project_id] = asyncio.Event()
            task = asyncio.create_task(
                self._run_project(self._projects[project_id]),
                name=f"session-event-monitor-{project_id}",
            )
            self._tasks[project_id] = task
        self._started = True
        logger.info(
            "session.monitor.started projects=%s",
            ",".join(self._project_order),
        )

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stop_event.set()
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for client in list(self._clients.values()):
            await self._close_client(client)
        self._clients.clear()
        self._started = False
        self._stopped = True
        try:
            self._state_store.close()
        except NotificationStateError as exc:
            logger.warning("session.monitor.state_store.close_failed error=%s", exc)
        logger.info("session.monitor.stopped")

    async def _run_project(self, project: ProjectConfig) -> None:
        project_id = project.id
        client = self._client_factory(project)
        self._clients[project_id] = client
        baseline_done = False
        backoff = self._initial_backoff

        while not self._stop_event.is_set():
            stream: Any = None
            connected_at: float | None = None
            try:
                stream = client.subscribe_events()
                first = await anext(stream)
                if not baseline_done:
                    await self._establish_baseline(project_id, client)
                    baseline_done = True
                else:
                    await self._reconcile_after_reconnect(project_id, client)
                connected_at = time.monotonic()
                self._ready_events[project_id].set()
                logger.info(
                    "session.monitor.connected project=%s baseline_sessions=%s active_sessions=%s",
                    project_id,
                    len(self._known_sessions[project_id]),
                    len(self._active_sessions[project_id]),
                )
                if first.type != "server.connected":
                    await self._handle_event(project, client, first)
                async for event in stream:
                    if self._stop_event.is_set():
                        break
                    await self._handle_event(project, client, event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "session.monitor.stream_failed project=%s operation=sse error=%s",
                    project_id,
                    self._safe_error_text(exc),
                )
            finally:
                if stream is not None:
                    await self._close_stream(stream)

            if self._stop_event.is_set():
                break
            if (
                connected_at is not None
                and time.monotonic() - connected_at >= self._stable_connection_seconds
            ):
                backoff = self._initial_backoff
            delay = self._backoff_delay(backoff)
            logger.info(
                "session.monitor.reconnect project=%s delay_seconds=%.3f",
                project_id,
                delay,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            backoff = min(self._max_backoff, max(backoff * 2, 0.001))

    def _backoff_delay(self, backoff: float) -> float:
        if backoff <= 0:
            return 0.0
        jitter = (
            random.uniform(1 - self._backoff_jitter, 1 + self._backoff_jitter)
            if self._backoff_jitter
            else 1.0
        )
        return min(self._max_backoff, backoff * jitter)

    def _safe_error_text(self, exc: BaseException) -> str:
        summary = format_exception_summary(exc, secrets=self._secrets)
        return sanitize_diagnostic_text(
            summary,
            secrets=self._secrets,
            max_length=1000,
        )

    async def _close_stream(self, stream: Any) -> None:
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
                "session.monitor.stream_close_failed error=%s",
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
                "session.monitor.client_close_failed error=%s",
                self._safe_error_text(exc),
            )

    async def _establish_baseline(
        self,
        project_id: str,
        client: OpenCodeClient,
    ) -> None:
        page = await client.list_sessions(limit=self._baseline_session_limit, order="desc")
        known = self._known_sessions[project_id]
        titles = self._titles[project_id]
        known.clear()
        titles.clear()
        for session in page.data:
            known.add(session.id)
            titles[session.id] = session.title
            self._claim_key(project_id, f"session.created:{session.id}", silent=True)
        active = await self._safe_active_sessions(project_id, client)
        if active is None:
            self._active_sessions[project_id] = set()
            self._active_baseline_known[project_id] = False
        else:
            self._active_sessions[project_id] = set(active)
            self._active_baseline_known[project_id] = True
        logger.info(
            "session.monitor.baseline project=%s sessions=%s active=%s active_known=%s",
            project_id,
            len(known),
            len(self._active_sessions[project_id]),
            self._active_baseline_known[project_id],
        )

    async def _reconcile_after_reconnect(
        self,
        project_id: str,
        client: OpenCodeClient,
    ) -> None:
        page = await client.list_sessions(limit=self._baseline_session_limit, order="desc")
        known = self._known_sessions[project_id]
        titles = self._titles[project_id]
        observed_ids = {session.id for session in page.data}
        for session in page.data:
            titles[session.id] = session.title
        new_sessions = sorted(observed_ids - known)
        for session_id in new_sessions:
            title = titles.get(session_id)
            origin, task_id, resolved_title = self._classify(
                project_id,
                session_id,
                title,
            )
            if not self._claim_key(project_id, f"session.created:{session_id}"):
                continue
            known.add(session_id)
            if origin is SessionOrigin.EXTERNAL_UNKNOWN:
                await self._notify(
                    SessionEventNotification(
                        kind=SessionEventKind.SESSION_CREATED,
                        project_id=project_id,
                        session_id=session_id,
                        session_title=resolved_title,
                        timestamp=None,
                        origin=origin,
                        task_id=task_id,
                    )
                )
        known.update(new_sessions)

        active = await self._safe_active_sessions(project_id, client)
        if active is None:
            logger.warning(
                "session.monitor.reconcile_active_unavailable project=%s",
                project_id,
            )
            return
        current_active = set(active)
        if not self._active_baseline_known[project_id]:
            self._active_sessions[project_id] = current_active
            self._active_baseline_known[project_id] = True
            return
        previous_active = self._active_sessions[project_id]
        newly_active = sorted(current_active - previous_active)
        disappeared = sorted(previous_active - current_active)
        self._active_sessions[project_id] = current_active
        for session_id in newly_active:
            title = await self._fetch_title(project_id, client, session_id)
            origin, task_id, resolved_title = self._classify(
                project_id,
                session_id,
                title,
            )
            if origin is SessionOrigin.SUPERVISOR_MANAGED:
                continue
            logger.info(
                "session.monitor.recovered_start project=%s session=%s",
                project_id,
                session_id,
            )
            await self._notify(
                SessionEventNotification(
                    kind=SessionEventKind.EXECUTION_STARTED,
                    project_id=project_id,
                    session_id=session_id,
                    session_title=resolved_title,
                    timestamp=None,
                    origin=origin,
                    task_id=task_id,
                    outcome=active.get(session_id),
                )
            )
        for session_id in disappeared:
            await self._reconcile_missed_completion(project_id, client, session_id)

    async def _reconcile_missed_completion(
        self,
        project_id: str,
        client: OpenCodeClient,
        session_id: str,
    ) -> None:
        title = await self._fetch_title(project_id, client, session_id)
        origin, task_id, resolved_title = self._classify(
            project_id,
            session_id,
            title,
        )
        if origin is SessionOrigin.SUPERVISOR_MANAGED:
            return
        try:
            session = await client.get_session(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "session.monitor.recovery_get_session_failed project=%s session=%s error=%s",
                project_id,
                session_id,
                self._safe_error_text(exc),
            )
            return
        if session.outcome not in _TERMINAL_OUTCOMES:
            return
        try:
            messages = await client.get_messages(session_id, limit=1, order="desc")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "session.monitor.recovery_get_messages_failed project=%s session=%s error=%s",
                project_id,
                session_id,
                self._safe_error_text(exc),
            )
            messages = None
        latest_message_id = (
            messages.data[0].id
            if messages is not None and messages.data and hasattr(messages.data[0], "id")
            else None
        )
        if latest_message_id is not None and not self._claim_key(
            project_id,
            f"recovery.completed:{session_id}:{session.outcome}:{latest_message_id}",
        ):
            return
        logger.info(
            "session.monitor.recovered_completion project=%s session=%s outcome=%s",
            project_id,
            session_id,
            session.outcome,
        )
        summary = await self._fetch_completion_summary(project_id, client, session_id)
        await self._notify(
            SessionEventNotification(
                kind=self._completion_kind(session.outcome),
                project_id=project_id,
                session_id=session_id,
                session_title=resolved_title,
                timestamp=(
                    session.time.updated if isinstance(session.time.updated, (int, float)) else None
                ),
                origin=origin,
                task_id=task_id,
                outcome=session.outcome,
                summary=summary,
            )
        )

    async def _safe_active_sessions(
        self,
        project_id: str,
        client: OpenCodeClient,
    ) -> dict[str, str] | None:
        getter = getattr(client, "get_active_sessions", None)
        if not callable(getter):
            logger.warning(
                "session.monitor.active_unavailable project=%s reason=client_unsupported",
                project_id,
            )
            return None
        try:
            active = await getter()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "session.monitor.active_unavailable project=%s error=%s",
                project_id,
                self._safe_error_text(exc),
            )
            return None
        if not isinstance(active, dict):
            logger.warning(
                "session.monitor.active_invalid project=%s actual_type=%s",
                project_id,
                type(active).__name__,
            )
            return None
        return {str(session_id): str(status) for session_id, status in active.items()}

    async def _fetch_title(
        self,
        project_id: str,
        client: OpenCodeClient,
        session_id: str,
    ) -> str | None:
        titles = self._titles[project_id]
        if session_id in titles and titles[session_id] is not None:
            return titles[session_id]
        try:
            session = await client.get_session(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "session.monitor.title_unavailable project=%s session=%s error=%s",
                project_id,
                session_id,
                self._safe_error_text(exc),
            )
            return titles.get(session_id)
        titles[session_id] = session.title
        return session.title

    def _classify(
        self,
        project_id: str,
        session_id: str,
        title: str | None,
    ) -> tuple[SessionOrigin, str | None, str | None]:
        task: object | None = None
        if self._task_lookup is not None:
            try:
                task = self._task_lookup(session_id)
            except Exception:
                logger.exception(
                    "session.monitor.task_lookup_failed project=%s session=%s",
                    project_id,
                    session_id,
                )
        if task is not None:
            task_id = getattr(task, "id", None)
            return (
                SessionOrigin.SUPERVISOR_MANAGED,
                str(task_id) if task_id is not None else None,
                title,
            )
        if title is not None and title.startswith("Supervisor task "):
            return SessionOrigin.SUPERVISOR_MANAGED, None, title
        return SessionOrigin.EXTERNAL_UNKNOWN, None, title

    async def _fetch_completion_summary(
        self,
        project_id: str,
        client: OpenCodeClient,
        session_id: str,
    ) -> str | None:
        if not self._include_completion_summary:
            return None
        try:
            recent = await client.get_messages(session_id, limit=5, order="desc")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "session.monitor.summary_failed project=%s session=%s error=%s",
                project_id,
                session_id,
                self._safe_error_text(exc),
            )
            return None
        chronological = recent.model_copy(update={"data": list(reversed(recent.data))})
        summary = analyze_messages(chronological)
        if not summary.final_response:
            return None
        return prepare_notification_summary(
            summary.final_response,
            self._summary_max_chars,
        )

    def _claim_key(
        self,
        project_id: str,
        key: str,
        *,
        silent: bool = False,
    ) -> bool:
        memory_key = (project_id, key)
        if memory_key in self._memory_claims:
            return False
        try:
            claimed = self._state_store.claim(project_id, key)
        except NotificationStateError as exc:
            logger.error(
                "session.monitor.dedup_failed project=%s key=%s error=%s",
                project_id,
                sanitize_diagnostic_text(key, secrets=self._secrets, max_length=300),
                exc,
            )
            claimed = True
        if not claimed:
            self._memory_claims.add(memory_key)
            return False
        self._memory_claims.add(memory_key)
        if not silent:
            logger.debug(
                "session.monitor.dedup_claimed project=%s key=%s",
                project_id,
                key,
            )
        return True

    @staticmethod
    def _event_validation_error(event: OpenCodeEvent) -> str | None:
        data = event.data
        session_id = data.get("sessionID")
        if not isinstance(session_id, str) or not session_id.startswith("ses"):
            return "sessionID must be a string matching ^ses"
        if event.type == "session.created":
            title = data.get("title")
            if title is not None and not isinstance(title, str):
                return "title must be a string when present"
            if "projectID" in data and not isinstance(data["projectID"], str):
                return "projectID must be a string"
        elif event.type == "session.execution.failed":
            error = data.get("error")
            if not isinstance(error, dict):
                return "error must be a structured object"
            if not isinstance(error.get("type"), str) or not isinstance(error.get("message"), str):
                return "error.type and error.message must be strings"
        elif event.type == "session.execution.interrupted":
            reason = data.get("reason")
            if reason not in {"user", "shutdown", "superseded", "inactivity"}:
                return "reason must be a supported interruption reason"
        return None

    async def _handle_event(
        self,
        project: ProjectConfig,
        client: OpenCodeClient,
        event: OpenCodeEvent,
    ) -> None:
        if event.type == "server.connected":
            logger.debug(
                "session.monitor.connection_event project=%s event_id=%s",
                project.id,
                event.id,
            )
            return
        if event.type not in INTERESTING_EVENT_TYPES:
            logger.debug(
                "session.monitor.event_ignored project=%s event_type=%s event_id=%s "
                "reason=not_relevant",
                project.id,
                event.type,
                event.id,
            )
            return
        validation_error = self._event_validation_error(event)
        if validation_error is not None:
            logger.warning(
                "session.monitor.event_malformed project=%s event_type=%s event_id=%s reason=%s",
                project.id,
                event.type,
                event.id,
                validation_error,
            )
            return
        session_id = event.session_id
        if session_id is None:
            logger.warning(
                "session.monitor.event_malformed project=%s event_type=%s event_id=%s "
                "reason=missing_session_id",
                project.id,
                event.type,
                event.id,
            )
            return
        if event.type == "session.created":
            await self._handle_session_created(project.id, client, event, session_id)
        elif event.type == "session.execution.started":
            await self._handle_execution_started(project.id, client, event, session_id)
        elif event.type in {
            "session.execution.succeeded",
            "session.execution.failed",
            "session.execution.interrupted",
        }:
            await self._handle_execution_completed(project.id, client, event, session_id)
        elif event.type == "session.idle":
            await self._handle_session_idle(project.id, client, event, session_id)

    async def _handle_session_created(
        self,
        project_id: str,
        client: OpenCodeClient,
        event: OpenCodeEvent,
        session_id: str,
    ) -> None:
        data = event.data
        provided_title = data.get("title")
        if isinstance(provided_title, str):
            self._titles[project_id][session_id] = provided_title
            title = provided_title
        else:
            title = await self._fetch_title(project_id, client, session_id)
        self._known_sessions[project_id].add(session_id)
        origin, task_id, resolved_title = self._classify(project_id, session_id, title)
        if not self._claim_key(project_id, f"session.created:{session_id}"):
            return
        if origin is SessionOrigin.SUPERVISOR_MANAGED:
            logger.debug(
                "session.monitor.supervisor_session_suppressed project=%s session=%s "
                "kind=session.created",
                project_id,
                session_id,
            )
            return
        logger.info(
            "session.monitor.session_created project=%s session=%s event_id=%s",
            project_id,
            session_id,
            event.id,
        )
        await self._notify(
            SessionEventNotification(
                kind=SessionEventKind.SESSION_CREATED,
                project_id=project_id,
                session_id=session_id,
                session_title=resolved_title,
                timestamp=event.created,
                origin=origin,
                task_id=task_id,
                event_id=event.id,
            )
        )

    async def _handle_execution_started(
        self,
        project_id: str,
        client: OpenCodeClient,
        event: OpenCodeEvent,
        session_id: str,
    ) -> None:
        self._known_sessions[project_id].add(session_id)
        title = await self._fetch_title(project_id, client, session_id)
        origin, task_id, resolved_title = self._classify(project_id, session_id, title)
        active = self._active_sessions[project_id]
        if origin is SessionOrigin.SUPERVISOR_MANAGED:
            active.add(session_id)
            self._claim_key(project_id, f"execution.started:{session_id}:{event.id}")
            logger.debug(
                "session.monitor.supervisor_session_suppressed project=%s session=%s "
                "kind=execution.started",
                project_id,
                session_id,
            )
            return
        if session_id in active:
            self._claim_key(project_id, f"execution.started:{session_id}:{event.id}")
            return
        if not self._claim_key(project_id, f"execution.started:{session_id}:{event.id}"):
            return
        active.add(session_id)
        logger.info(
            "session.monitor.execution_started project=%s session=%s event_id=%s",
            project_id,
            session_id,
            event.id,
        )
        await self._notify(
            SessionEventNotification(
                kind=SessionEventKind.EXECUTION_STARTED,
                project_id=project_id,
                session_id=session_id,
                session_title=resolved_title,
                timestamp=event.created,
                origin=origin,
                task_id=task_id,
                event_id=event.id,
            )
        )

    async def _handle_execution_completed(
        self,
        project_id: str,
        client: OpenCodeClient,
        event: OpenCodeEvent,
        session_id: str,
    ) -> None:
        title = await self._fetch_title(project_id, client, session_id)
        origin, task_id, resolved_title = self._classify(project_id, session_id, title)
        if origin is SessionOrigin.SUPERVISOR_MANAGED:
            self._active_sessions[project_id].discard(session_id)
            self._claim_key(project_id, f"execution.completed:{session_id}:{event.id}")
            logger.debug(
                "session.monitor.supervisor_session_suppressed project=%s session=%s kind=%s",
                project_id,
                session_id,
                event.type,
            )
            return
        if not self._claim_key(project_id, f"execution.completed:{session_id}:{event.id}"):
            return
        self._active_sessions[project_id].discard(session_id)
        outcome = self._outcome_for_event(event.type)
        error_text = None
        reason = None
        if outcome == "failed":
            error_text = self._format_structured_error(event.error)
        elif outcome == "interrupted":
            raw_reason = event.data.get("reason")
            reason = str(raw_reason) if raw_reason is not None else None
        logger.info(
            "session.monitor.execution_completed project=%s session=%s outcome=%s event_id=%s",
            project_id,
            session_id,
            outcome,
            event.id,
        )
        summary = await self._fetch_completion_summary(project_id, client, session_id)
        await self._notify(
            SessionEventNotification(
                kind=self._completion_kind(outcome),
                project_id=project_id,
                session_id=session_id,
                session_title=resolved_title,
                timestamp=event.created,
                origin=origin,
                task_id=task_id,
                event_id=event.id,
                outcome=outcome,
                error=error_text,
                reason=reason,
                summary=summary,
            )
        )

    async def _handle_session_idle(
        self,
        project_id: str,
        client: OpenCodeClient,
        event: OpenCodeEvent,
        session_id: str,
    ) -> None:
        if session_id not in self._active_sessions[project_id]:
            return
        title = await self._fetch_title(project_id, client, session_id)
        origin, task_id, resolved_title = self._classify(project_id, session_id, title)
        if origin is SessionOrigin.SUPERVISOR_MANAGED:
            self._active_sessions[project_id].discard(session_id)
            return
        try:
            session = await client.get_session(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "session.monitor.idle_get_session_failed project=%s session=%s error=%s",
                project_id,
                session_id,
                self._safe_error_text(exc),
            )
            return
        if session.outcome not in _TERMINAL_OUTCOMES:
            return
        if not self._claim_key(
            project_id,
            f"execution.completed.idle:{session_id}:{event.id}:{session.outcome}",
        ):
            return
        self._active_sessions[project_id].discard(session_id)
        logger.info(
            "session.monitor.execution_completed_via_idle project=%s session=%s outcome=%s",
            project_id,
            session_id,
            session.outcome,
        )
        summary = await self._fetch_completion_summary(project_id, client, session_id)
        await self._notify(
            SessionEventNotification(
                kind=self._completion_kind(session.outcome),
                project_id=project_id,
                session_id=session_id,
                session_title=resolved_title,
                timestamp=event.created,
                origin=origin,
                task_id=task_id,
                event_id=event.id,
                outcome=session.outcome,
                summary=summary,
            )
        )

    @staticmethod
    def _outcome_for_event(event_type: str) -> str:
        if event_type == "session.execution.succeeded":
            return "succeeded"
        if event_type == "session.execution.failed":
            return "failed"
        return "interrupted"

    @staticmethod
    def _completion_kind(outcome: str) -> SessionEventKind:
        if outcome == "succeeded":
            return SessionEventKind.EXECUTION_SUCCEEDED
        if outcome == "failed":
            return SessionEventKind.EXECUTION_FAILED
        return SessionEventKind.EXECUTION_INTERRUPTED

    @staticmethod
    def _format_structured_error(error: object) -> str | None:
        if not isinstance(error, dict):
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

    async def _notify(self, notification: SessionEventNotification) -> None:
        callback = self._on_notification
        if callback is None:
            return
        if notification.error:
            notification = replace(
                notification,
                error=sanitize_diagnostic_text(
                    notification.error,
                    secrets=self._secrets,
                    max_length=500,
                ),
            )
        try:
            result = callback(notification)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "session.monitor.notification_failed project=%s session=%s kind=%s error=%s",
                notification.project_id,
                notification.session_id,
                notification.kind.value,
                self._safe_error_text(exc),
            )
