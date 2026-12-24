"""Shared test helpers and a deterministic in-memory OpenCode client fake."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_errors import OpenCodeHTTPError
from telegram_supervisor.opencode_models import (
    InboxUser,
    OpenCodeEvent,
    ServerInfo,
    SessionInfo,
    SessionList,
    SessionMessages,
)
from telegram_supervisor.persistence import TaskStore


def make_project(project_id: str = "blender", **overrides: object) -> ProjectConfig:
    data: dict[str, object] = {
        "id": project_id,
        "base_url": "http://opencode.test",
        "request_timeout_seconds": 1.0,
    }
    data.update(overrides)
    return ProjectConfig.model_validate(data)


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 3.0,
    interval: float = 0.005,
) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(interval)


def make_event(
    event_id: str,
    event_type: str,
    data: dict[str, Any],
    *,
    session_id: str | None = None,
) -> OpenCodeEvent:
    payload: dict[str, Any] = {"id": event_id, "type": event_type, "data": data}
    if event_type != "server.connected":
        payload["created"] = 1.0
    if session_id is not None:
        payload.setdefault("data", {})
        payload["durable"] = {
            "aggregateID": session_id,
            "seq": 0,
            "version": 1,
        }
        payload["location"] = {"directory": "/tmp/fake-opencode"}
    return OpenCodeEvent.model_validate(payload)


@dataclass
class FakeSession:
    id: str
    title: str | None
    outcome: str | None = None
    user_prompts: list[str] = field(default_factory=list)
    reply_text: str | None = None
    idle_outcome: str | None = None
    idle_error: dict[str, str] | None = None
    created_at: float = 1.0
    updated_at: float = 2.0
    messages: list[dict[str, Any]] | None = None
    active: bool = False


class FakeOpenCodeClient:
    """Deterministic scriptable OpenCode client for supervisor tests."""

    def __init__(self, *, name: str = "fake") -> None:
        self.name = name
        self.sessions: dict[str, FakeSession] = {}
        self.create_session_calls: list[str | None] = []
        self.prompt_calls: list[tuple[str, str]] = []
        self.get_session_calls: list[str] = []
        self.get_messages_calls: list[str] = []
        self.get_messages_queries: list[dict[str, Any]] = []
        self.list_sessions_calls: list[dict[str, Any]] = []
        self.get_active_sessions_calls = 0
        self.subscribe_types_calls: list[Any] = []
        self.active_sessions_override: dict[str, str] | None = None
        self.interrupt_calls: list[str] = []
        self.subscribe_calls = 0
        self.closed_streams = 0
        self.closed = False

        self.server_info_errors: deque[BaseException | None] = deque()
        self.server_info_always_error: BaseException | None = None
        self.create_session_errors: deque[BaseException | None] = deque()
        self.prompt_errors: deque[BaseException | None] = deque()
        self.get_session_errors: deque[BaseException | None] = deque()
        self.get_messages_errors: deque[BaseException | None] = deque()
        self.list_sessions_errors: deque[BaseException | None] = deque()
        self.active_sessions_errors: deque[BaseException | None] = deque()
        self.interrupt_errors: deque[BaseException | None] = deque()
        self.get_session_always_error: BaseException | None = None
        self.get_messages_always_error: BaseException | None = None
        self.list_sessions_always_error: BaseException | None = None
        self.active_sessions_always_error: BaseException | None = None
        self.interrupt_result = True
        self.auto_complete_interrupt = True
        self.create_session_gate: asyncio.Event | None = None

        self._session_counter = 0
        self._event_counter = 0
        self._subscribers: list[asyncio.Queue[OpenCodeEvent | BaseException | None]] = []

    @staticmethod
    def _maybe_raise(
        errors: deque[BaseException | None],
        always: BaseException | None = None,
    ) -> None:
        if always is not None:
            raise always
        if errors:
            error = errors.popleft()
            if error is not None:
                raise error

    def _require_session(self, session_id: str) -> FakeSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise OpenCodeHTTPError(
                404,
                method="GET",
                path=f"/api/session/{session_id}",
                tag="SessionNotFoundError",
                message=f"Session not found: {session_id}",
                body={"_tag": "SessionNotFoundError", "sessionID": session_id},
            )
        return session

    def _session_info(self, session: FakeSession) -> SessionInfo:
        return SessionInfo.model_validate(
            {
                "id": session.id,
                "projectID": "fake_project",
                "cost": 0.0,
                "tokens": {
                    "input": 0.0,
                    "output": 0.0,
                    "reasoning": 0.0,
                    "cache": {"read": 0.0, "write": 0.0},
                },
                "time": {"created": session.created_at, "updated": session.updated_at},
                "location": {"directory": "/tmp/fake-opencode"},
                "title": session.title,
                "outcome": session.outcome,
            }
        )

    def _session_message_dicts(self, session: FakeSession) -> list[dict[str, Any]]:
        if session.messages is not None:
            return [dict(item) for item in session.messages]
        messages: list[dict[str, Any]] = []
        for index, prompt in enumerate(session.user_prompts, start=1):
            messages.append(
                {
                    "id": f"msg_u{index}",
                    "time": {"created": float(index)},
                    "type": "user",
                    "text": prompt,
                }
            )
        if session.reply_text is not None:
            messages.append(
                {
                    "id": "msg_assistant",
                    "time": {"created": 10.0},
                    "type": "assistant",
                    "agent": "fake-agent",
                    "model": {"id": "fake-model", "providerID": "fake"},
                    "content": [{"type": "text", "text": session.reply_text}],
                }
            )
        if session.idle_outcome is not None:
            idle: dict[str, Any] = {
                "id": "msg_idle",
                "time": {"created": 11.0},
                "type": "idle",
                "outcome": session.idle_outcome,
            }
            if session.idle_error is not None:
                idle["error"] = session.idle_error
            messages.append(idle)
        return messages

    def _session_messages(
        self,
        session: FakeSession,
        *,
        limit: int | None = None,
        order: str | None = None,
        message_type: str | None = None,
    ) -> SessionMessages:
        messages = self._session_message_dicts(session)
        if message_type is not None:
            messages = [message for message in messages if message.get("type") == message_type]
        if order == "desc":
            messages.reverse()
        if limit is not None:
            messages = messages[:limit]
        return SessionMessages.model_validate(
            {
                "data": messages,
                "cursor": {"previous": None, "next": None},
            }
        )

    def _next_event(
        self,
        event_type: str,
        data: dict[str, Any],
        session_id: str | None = None,
    ) -> OpenCodeEvent:
        self._event_counter += 1
        return make_event(
            f"evt_{self._event_counter}",
            event_type,
            data,
            session_id=session_id,
        )

    def emit_event(
        self,
        session_id: str,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> OpenCodeEvent:
        event_data = dict(data or {})
        event_data.setdefault("sessionID", session_id)
        event = self._next_event(event_type, event_data, session_id=session_id)
        for queue in list(self._subscribers):
            queue.put_nowait(event)
        return event

    def send_event(self, event: OpenCodeEvent) -> None:
        """Deliver an existing event object to all subscribers (for duplicate tests)."""

        for queue in list(self._subscribers):
            queue.put_nowait(event)

    def disconnect_streams(self, error: BaseException | None = None) -> None:
        for queue in list(self._subscribers):
            queue.put_nowait(error)

    def emit_interrupted_event(
        self,
        session_id: str,
        *,
        mark_terminal: bool = True,
    ) -> None:
        session = self._require_session(session_id)
        if mark_terminal:
            session.outcome = "interrupted"
            session.idle_outcome = "interrupted"
            session.active = False
        self.emit_event(
            session_id,
            "session.execution.interrupted",
            {"sessionID": session_id, "reason": "user"},
        )
        self.emit_event(session_id, "session.idle", {"sessionID": session_id})

    def complete_success(
        self,
        session_id: str,
        reply: str = "done",
        *,
        include_started: bool = True,
    ) -> None:
        session = self._require_session(session_id)
        session.outcome = "succeeded"
        session.active = False
        session.reply_text = reply
        session.idle_outcome = "succeeded"
        if include_started:
            self.emit_event(
                session_id,
                "session.execution.started",
                {"sessionID": session_id},
            )
        self.emit_event(
            session_id,
            "session.execution.succeeded",
            {"sessionID": session_id},
        )
        self.emit_event(session_id, "session.idle", {"sessionID": session_id})

    def fail_session(
        self,
        session_id: str,
        *,
        error_type: str = "mock_failure",
        error_message: str = "Mock execution failed",
        include_started: bool = True,
    ) -> None:
        session = self._require_session(session_id)
        error = {"type": error_type, "message": error_message}
        session.outcome = "failed"
        session.active = False
        session.idle_outcome = "failed"
        session.idle_error = error
        if include_started:
            self.emit_event(
                session_id,
                "session.execution.started",
                {"sessionID": session_id},
            )
        self.emit_event(
            session_id,
            "session.execution.failed",
            {"sessionID": session_id, "error": error},
        )
        self.emit_event(session_id, "session.idle", {"sessionID": session_id})

    async def get_server_info(self) -> ServerInfo:
        self._maybe_raise(self.server_info_errors, self.server_info_always_error)
        return ServerInfo.model_validate(
            {
                "version": "2.6.7",
                "pid": 1,
                "urls": [],
                "paths": {"tmp": "/tmp"},
            }
        )

    async def list_sessions(
        self,
        *,
        limit: int | None = None,
        order: str | None = "desc",
        search: str | None = None,
        parent_id: str | None = None,
        archived: bool | None = None,
        directory: str | None = None,
        project: str | None = None,
        subpath: str | None = None,
        cursor: str | None = None,
    ) -> SessionList:
        self.list_sessions_calls.append(
            {
                "limit": limit,
                "order": order,
                "search": search,
                "parent_id": parent_id,
                "archived": archived,
                "directory": directory,
                "project": project,
                "subpath": subpath,
                "cursor": cursor,
            }
        )
        self._maybe_raise(self.list_sessions_errors, self.list_sessions_always_error)
        sessions = list(self.sessions.values())
        if search is not None:
            needle = search.casefold()
            sessions = [
                session
                for session in sessions
                if session.title is not None and needle in session.title.casefold()
            ]
        reverse = (order or "desc") == "desc"
        sessions.sort(
            key=lambda session: (session.updated_at, session.created_at, session.id),
            reverse=reverse,
        )
        if limit is not None:
            sessions = sessions[:limit]
        data = [self._session_info(session).model_dump(by_alias=True) for session in sessions]
        return SessionList.model_validate(
            {
                "data": data,
                "cursor": {"previous": None, "next": None},
            }
        )

    async def get_active_sessions(self) -> dict[str, str]:
        self.get_active_sessions_calls += 1
        self._maybe_raise(self.active_sessions_errors, self.active_sessions_always_error)
        if self.active_sessions_override is not None:
            return dict(self.active_sessions_override)
        return {
            session_id: "running" for session_id, session in self.sessions.items() if session.active
        }

    async def list_active_sessions(self) -> dict[str, str]:
        return await self.get_active_sessions()

    async def create_session(self, *, title: str | None = None) -> SessionInfo:
        self.create_session_calls.append(title)
        self._maybe_raise(self.create_session_errors)
        if self.create_session_gate is not None:
            await self.create_session_gate.wait()
        self._session_counter += 1
        session_id = f"ses_fake_{self._session_counter}"
        session = FakeSession(id=session_id, title=title)
        self.sessions[session_id] = session
        return self._session_info(session)

    async def get_session(self, session_id: str) -> SessionInfo:
        self.get_session_calls.append(session_id)
        self._maybe_raise(self.get_session_errors, self.get_session_always_error)
        return self._session_info(self._require_session(session_id))

    async def send_prompt(self, session_id: str, prompt: str) -> InboxUser:
        self.prompt_calls.append((session_id, prompt))
        self._maybe_raise(self.prompt_errors)
        session = self._require_session(session_id)
        session.user_prompts.append(prompt)
        session.active = True
        return InboxUser.model_validate(
            {
                "id": f"msg_inbox_{len(self.prompt_calls)}",
                "sessionID": session_id,
                "time": {"created": 1.0},
                "type": "user",
                "payload": {"text": prompt},
                "delivery": "steer",
            }
        )

    async def get_messages(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: str | None = None,
        message_type: str | None = None,
        cursor: str | None = None,
    ) -> SessionMessages:
        self.get_messages_calls.append(session_id)
        self.get_messages_queries.append(
            {
                "limit": limit,
                "order": order,
                "message_type": message_type,
                "cursor": cursor,
            }
        )
        self._maybe_raise(self.get_messages_errors, self.get_messages_always_error)
        session = self._require_session(session_id)
        return self._session_messages(
            session,
            limit=limit,
            order=order,
            message_type=message_type,
        )

    async def interrupt(self, session_id: str, *, resume: bool | None = None) -> bool:
        self.interrupt_calls.append(session_id)
        self._maybe_raise(self.interrupt_errors)
        session = self._require_session(session_id)
        if not self.interrupt_result:
            return False
        session.active = False
        if self.auto_complete_interrupt:
            self.emit_interrupted_event(session_id)
        return True

    async def subscribe_events(
        self,
        *,
        types: Sequence[str] | None = None,
    ) -> AsyncIterator[OpenCodeEvent]:
        self.subscribe_calls += 1
        self.subscribe_types_calls.append(types)
        queue: asyncio.Queue[OpenCodeEvent | BaseException | None] = asyncio.Queue()
        self._subscribers.append(queue)
        try:
            self._event_counter += 1
            yield make_event(
                f"evt_{self._event_counter}",
                "server.connected",
                {"stream": f"stream_{self.subscribe_calls}"},
            )
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            if queue in self._subscribers:
                self._subscribers.remove(queue)
            self.closed_streams += 1

    async def aclose(self) -> None:
        self.closed = True
        self.disconnect_streams(None)


def make_store(path: str) -> TaskStore:
    store = TaskStore(path)
    store.initialize()
    return store
