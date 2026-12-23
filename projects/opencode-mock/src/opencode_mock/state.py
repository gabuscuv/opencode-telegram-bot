"""In-memory state, execution lifecycle, and SSE event bus for the mock."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .config import Scenario, Settings
from .errors import ApiError, conflict_error, session_not_found_error
from .models import (
    AssistantMessage,
    AssistantText,
    AssistantTime,
    CreatedTime,
    IdleMessage,
    InboxUser,
    LocationRef,
    ModelRef,
    PermissionRule,
    PromptRequest,
    SessionCreateRequest,
    SessionInfo,
    SessionMessage,
    SessionTime,
    StructuredError,
    TokenUsage,
    UserMessage,
    UserPayload,
    model_json,
)

PROJECT_ID = "mock_project"
DEFAULT_AGENT = "mock-agent"
DEFAULT_MODEL = ModelRef(id="mock-model", providerID="mock")


@dataclass(slots=True)
class Execution:
    task: asyncio.Task[None]
    scenario: Scenario


@dataclass(slots=True)
class MockSession:
    id: str
    project_id: str
    location: LocationRef
    created: float
    updated: float
    title: str | None = None
    metadata: dict[str, Any] | None = None
    parent_id: str | None = None
    agent: str | None = None
    model: ModelRef | None = None
    permissions: list[PermissionRule] | None = None
    outcome: str | None = None
    messages: list[SessionMessage] = field(default_factory=list)
    inbox: dict[str, InboxUser] = field(default_factory=dict)
    scenario_override: Scenario | None = None
    execution: Execution | None = None
    durable_seq: int = 0


class EventBus:
    """Broadcasts events to all connected SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._closed = False

    def subscribe(self) -> asyncio.Queue[dict[str, Any] | None]:
        if self._closed:
            raise RuntimeError("Event bus is closed")
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        if self._closed:
            return
        for queue in list(self._subscribers):
            queue.put_nowait(event)

    def close(self) -> None:
        self._closed = True
        for queue in list(self._subscribers):
            queue.put_nowait(None)
        self._subscribers.clear()


class MockState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.default_scenario = settings.default_scenario
        self.sessions: dict[str, MockSession] = {}
        self.bus = EventBus()
        self._session_counter = 0
        self._message_counter = 0
        self._event_counter = 0
        self._stream_counter = 0
        self._used_message_ids: set[str] = set()
        self._inbox_index: dict[str, tuple[str, InboxUser]] = {}
        self._closed = False

    # --- Identifiers ------------------------------------------------------

    def _next_session_id(self) -> str:
        while True:
            self._session_counter += 1
            candidate = f"ses_{self._session_counter}"
            if candidate not in self.sessions:
                return candidate

    def _next_message_id(self) -> str:
        while True:
            self._message_counter += 1
            candidate = f"msg_{self._message_counter}"
            if candidate not in self._used_message_ids:
                self._used_message_ids.add(candidate)
                return candidate

    def _next_event_id(self) -> str:
        self._event_counter += 1
        return f"evt_{self._event_counter}"

    def next_stream_id(self) -> str:
        self._stream_counter += 1
        return f"stream_{self._stream_counter}"

    # --- Events -----------------------------------------------------------

    def connected_event(self, stream_id: str) -> dict[str, Any]:
        return {
            "id": self._next_event_id(),
            "type": "server.connected",
            "data": {"stream": stream_id},
        }

    def _location_dict(self, session: MockSession) -> dict[str, str]:
        return {"directory": session.location.directory}

    def _make_durable_event(
        self,
        session: MockSession,
        event_type: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        event = {
            "id": self._next_event_id(),
            "created": time.time(),
            "type": event_type,
            "durable": {
                "aggregateID": session.id,
                "seq": session.durable_seq,
                "version": 1,
            },
            "location": self._location_dict(session),
            "data": data,
        }
        session.durable_seq += 1
        self.bus.publish(event)
        return event

    def _emit_idle(self, session: MockSession) -> None:
        event = {
            "id": self._next_event_id(),
            "created": time.time(),
            "type": "session.idle",
            "location": self._location_dict(session),
            "data": {"sessionID": session.id},
        }
        self.bus.publish(event)

    # --- Sessions ---------------------------------------------------------

    def active_sessions(self) -> dict[str, str]:
        """Return deterministic active-session status map for running executions."""

        return {
            session.id: "running"
            for session in self.sessions.values()
            if session.execution is not None
        }

    def get_session(self, session_id: str) -> MockSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise ApiError(404, session_not_found_error(session_id))
        return session

    @staticmethod
    def _matches_search(pattern: str, value: str) -> bool:
        pieces: list[str] = [".*"]
        for character in pattern:
            if character == "%":
                pieces.append(".*")
            elif character == "_":
                pieces.append(".")
            else:
                pieces.append(re.escape(character))
        pieces.append(".*")
        return re.fullmatch("".join(pieces), value, flags=re.IGNORECASE) is not None

    def list_sessions(
        self,
        *,
        limit: int | None = None,
        order: str = "desc",
        search: str | None = None,
        parent_id: str | None = None,
        root_only: bool = False,
        archived: bool | None = None,
        directory: str | None = None,
        project: str | None = None,
        subpath: str | None = None,
    ) -> list[MockSession]:
        sessions = list(self.sessions.values())
        if search is not None:
            sessions = [
                session
                for session in sessions
                if session.title is not None and self._matches_search(search, session.title)
            ]
        if root_only:
            sessions = [session for session in sessions if session.parent_id is None]
        elif parent_id is not None:
            sessions = [session for session in sessions if session.parent_id == parent_id]
        if archived is True:
            sessions = []
        if directory is not None:
            sessions = [session for session in sessions if session.location.directory == directory]
        if project is not None:
            sessions = [session for session in sessions if session.project_id == project]
        if subpath is not None:
            # The mock does not create sessions at a project subpath.
            sessions = []
        sessions.sort(
            key=lambda session: (session.updated, session.created, session.id),
            reverse=order == "desc",
        )
        if limit is not None:
            sessions = sessions[:limit]
        return sessions

    def create_session(self, request: SessionCreateRequest) -> MockSession:
        if request.id is not None and request.id in self.sessions:
            return self.sessions[request.id]

        parent: MockSession | None = None
        if request.parentID is not None:
            parent = self.sessions.get(request.parentID)
            if parent is None:
                raise ApiError(404, session_not_found_error(request.parentID))

        session_id = request.id if request.id is not None else self._next_session_id()
        if parent is not None:
            location = LocationRef(directory=parent.location.directory)
            metadata = request.metadata if request.metadata is not None else parent.metadata
            permissions = (
                [
                    PermissionRule(
                        action=rule.action,
                        resource=rule.resource,
                        effect=rule.effect,
                    )
                    for rule in request.permissions
                ]
                if request.permissions is not None
                else parent.permissions
            )
            agent = request.agent if request.agent is not None else parent.agent
            model = (
                ModelRef(
                    id=request.model.id,
                    providerID=request.model.providerID,
                    variant=request.model.variant,
                )
                if request.model is not None
                else parent.model
            )
            parent_id = parent.id
        else:
            directory = (
                request.location.directory
                if request.location is not None
                else self.settings.default_directory
            )
            location = LocationRef(directory=directory)
            metadata = request.metadata
            permissions = (
                [
                    PermissionRule(
                        action=rule.action,
                        resource=rule.resource,
                        effect=rule.effect,
                    )
                    for rule in request.permissions
                ]
                if request.permissions is not None
                else None
            )
            agent = request.agent
            model = (
                ModelRef(
                    id=request.model.id,
                    providerID=request.model.providerID,
                    variant=request.model.variant,
                )
                if request.model is not None
                else None
            )
            parent_id = None

        now = time.time()
        session = MockSession(
            id=session_id,
            project_id=PROJECT_ID,
            location=location,
            created=now,
            updated=now,
            title=request.title,
            metadata=metadata,
            parent_id=parent_id,
            agent=agent,
            model=model,
            permissions=permissions,
        )
        self.sessions[session_id] = session

        data: dict[str, Any] = {
            "sessionID": session.id,
            "projectID": session.project_id,
            "location": self._location_dict(session),
            "slug": session.id,
            "version": self.settings.version,
        }
        if session.parent_id is not None:
            data["parentID"] = session.parent_id
        if session.title is not None:
            data["title"] = session.title
        if session.agent is not None:
            data["agent"] = session.agent
        if session.model is not None:
            data["model"] = model_json(session.model)
        if session.metadata is not None:
            data["metadata"] = session.metadata
        if session.permissions is not None:
            data["permissions"] = [model_json(rule) for rule in session.permissions]
        self._make_durable_event(session, "session.created", data)
        return session

    def session_info(self, session: MockSession) -> SessionInfo:
        return SessionInfo(
            id=session.id,
            parentID=session.parent_id,
            projectID=session.project_id,
            agent=session.agent,
            model=session.model,
            cost=0.0,
            tokens=TokenUsage(),
            outcome=session.outcome,
            time=SessionTime(created=session.created, updated=session.updated),
            title=session.title,
            metadata=session.metadata,
            permissions=session.permissions,
            location=session.location,
        )

    # --- Prompting and execution -----------------------------------------

    def submit_prompt(self, session: MockSession, request: PromptRequest) -> InboxUser:
        if request.id is not None:
            existing = self._inbox_index.get(request.id)
            if existing is not None:
                existing_session_id, existing_item = existing
                if existing_session_id == session.id:
                    return existing_item
                raise ApiError(
                    409,
                    conflict_error(
                        "Message ID is already used in another session",
                        resource=existing_session_id,
                    ),
                )
            if request.id in self._used_message_ids:
                raise ApiError(
                    409,
                    conflict_error(
                        "Message ID is already used for another item",
                        resource=session.id,
                    ),
                )

        if session.execution is not None:
            raise ApiError(
                409,
                conflict_error(
                    "Session already has an active execution",
                    resource=session.id,
                ),
            )

        if request.id is not None:
            item_id = request.id
            self._used_message_ids.add(item_id)
        else:
            item_id = self._next_message_id()

        now = time.time()
        delivery = request.delivery if request.delivery is not None else "steer"
        payload = UserPayload(text=request.text, metadata=request.metadata)
        item = InboxUser(
            id=item_id,
            sessionID=session.id,
            time=CreatedTime(created=now),
            payload=payload,
            delivery=delivery,
        )
        session.inbox[item.id] = item
        self._inbox_index[item.id] = (session.id, item)
        session.updated = now

        self._make_durable_event(
            session,
            "session.inbox.enqueued",
            {
                "sessionID": session.id,
                "inboxID": item.id,
                "item": {
                    "type": "user",
                    "payload": model_json(payload),
                    "delivery": delivery,
                },
            },
        )

        if request.resume is False:
            return item

        self._start_execution(session, item)
        return item

    def _start_execution(self, session: MockSession, item: InboxUser) -> None:
        self._make_durable_event(
            session,
            "session.inbox.delivered",
            {"sessionID": session.id, "inboxID": item.id},
        )
        user_message = UserMessage(
            id=item.id,
            metadata=item.payload.metadata,
            time=CreatedTime(created=item.time.created),
            text=item.payload.text,
        )
        session.messages.append(user_message)
        session.outcome = None
        session.updated = time.time()
        self._make_durable_event(
            session,
            "session.execution.started",
            {"sessionID": session.id},
        )

        scenario = session.scenario_override or self.default_scenario
        task = asyncio.create_task(self._run_execution(session, scenario, item))
        session.execution = Execution(task=task, scenario=scenario)

    def _scenario_delay(self, scenario: Scenario) -> float:
        if scenario is Scenario.SUCCESS:
            return self.settings.success_delay
        if scenario is Scenario.FAILURE:
            return self.settings.failure_delay
        if scenario is Scenario.SLOW:
            return self.settings.slow_delay
        raise AssertionError(f"Unexpected delay scenario: {scenario}")

    async def _run_execution(
        self,
        session: MockSession,
        scenario: Scenario,
        item: InboxUser,
    ) -> None:
        try:
            if scenario is Scenario.NEVER_COMPLETE:
                await asyncio.Event().wait()
                return
            await asyncio.sleep(self._scenario_delay(scenario))
        except asyncio.CancelledError:
            raise

        current = session.execution
        if current is None or current.task is not asyncio.current_task():
            return
        session.execution = None
        self._complete_execution(session, scenario, item)

    def _complete_execution(
        self,
        session: MockSession,
        scenario: Scenario,
        item: InboxUser,
    ) -> None:
        now = time.time()
        session.updated = now
        if scenario is Scenario.FAILURE:
            error = StructuredError(
                type="mock_failure",
                message="Mock execution failed",
            )
            session.outcome = "failed"
            self._make_durable_event(
                session,
                "session.execution.failed",
                {"sessionID": session.id, "error": model_json(error)},
            )
            idle = IdleMessage(
                id=self._next_message_id(),
                time=CreatedTime(created=now),
                outcome="failed",
                error=error,
            )
            session.messages.append(idle)
        else:
            assistant = AssistantMessage(
                id=self._next_message_id(),
                time=AssistantTime(created=now),
                agent=session.agent or DEFAULT_AGENT,
                model=session.model or DEFAULT_MODEL,
                content=[AssistantText(text=f"Mock reply: {item.payload.text}")],
                finish="stop",
            )
            session.messages.append(assistant)
            session.outcome = "succeeded"
            self._make_durable_event(
                session,
                "session.execution.succeeded",
                {"sessionID": session.id},
            )
            idle = IdleMessage(
                id=self._next_message_id(),
                time=CreatedTime(created=now),
                outcome="succeeded",
            )
            session.messages.append(idle)
        session.updated = time.time()
        self._emit_idle(session)

    async def interrupt_session(self, session_id: str) -> bool:
        session = self.get_session(session_id)
        execution = session.execution
        if execution is None:
            return False

        execution.task.cancel()
        session.execution = None
        now = time.time()
        session.outcome = "interrupted"
        session.updated = now
        idle = IdleMessage(
            id=self._next_message_id(),
            time=CreatedTime(created=now),
            outcome="interrupted",
        )
        session.messages.append(idle)
        self._make_durable_event(
            session,
            "session.execution.interrupted",
            {"sessionID": session.id, "reason": "user"},
        )
        self._emit_idle(session)
        await asyncio.gather(execution.task, return_exceptions=True)
        return True

    # --- Messages ---------------------------------------------------------

    def list_messages(
        self,
        session: MockSession,
        *,
        message_type: str | None = None,
        order: str = "asc",
        limit: int | None = None,
    ) -> list[SessionMessage]:
        messages = list(session.messages)
        if message_type is not None:
            messages = [message for message in messages if message.type == message_type]
        if order == "desc":
            messages.reverse()
        if limit is not None:
            messages = messages[:limit]
        return messages

    # --- Admin ------------------------------------------------------------

    def set_scenario(self, scenario: Scenario, session_id: str | None = None) -> None:
        if session_id is None:
            self.default_scenario = scenario
            return
        session = self.get_session(session_id)
        session.scenario_override = scenario

    def scenario_overrides(self) -> dict[str, str]:
        return {
            session.id: session.scenario_override.value
            for session in self.sessions.values()
            if session.scenario_override is not None
        }

    # --- Shutdown ---------------------------------------------------------

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks: list[asyncio.Task[None]] = []
        for session in self.sessions.values():
            if session.execution is not None:
                session.execution.task.cancel()
                tasks.append(session.execution.task)
                session.execution = None
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.bus.close()
