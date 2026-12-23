"""FastAPI routes implementing the minimal OpenCode 2.6.7 API subset."""

from __future__ import annotations

import os
import re
import socket
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from .errors import ApiError, invalid_cursor_error, invalid_request_error
from .events import MESSAGE_TYPE_VALUES, format_sse_event, is_valid_event_type
from .models import (
    PromptRequest,
    ScenarioAdminRequest,
    ServerInfo,
    ServerPaths,
    SessionCreateRequest,
    SessionInterruptResponse,
    model_json,
    session_messages_response,
)
from .state import MockState

router = APIRouter()
admin_router = APIRouter()

_SESSION_ID_PATTERN = re.compile(r"^ses")


def _state(request: Request) -> MockState:
    state: MockState = request.app.state.mock
    return state


def _require_valid_session_id(session_id: str) -> str:
    if _SESSION_ID_PATTERN.match(session_id) is None:
        raise ApiError(
            400,
            invalid_request_error(
                "sessionID must match ^ses",
                field="sessionID",
            ),
        )
    return session_id


async def _parse_json_body[ModelT: BaseModel](request: Request, model_type: type[ModelT]) -> ModelT:
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(
            400,
            invalid_request_error("Invalid JSON request body"),
        ) from exc
    if not isinstance(payload, dict):
        raise ApiError(
            400,
            invalid_request_error("Request body must be a JSON object"),
        )
    try:
        return model_type.model_validate(payload)
    except ValidationError as exc:
        field: str | None = None
        errors = exc.errors()
        if errors:
            location = errors[0].get("loc", ())
            field = ".".join(str(part) for part in location) or None
        raise ApiError(
            400,
            invalid_request_error("Invalid request body", field=field),
        ) from exc


def _parse_event_types(request: Request) -> set[str] | None:
    raw_values = request.query_params.getlist("types")
    if not raw_values:
        return None
    selected: set[str] = set()
    for raw in raw_values:
        for part in raw.split(","):
            candidate = part.strip()
            if not candidate or not is_valid_event_type(candidate):
                raise ApiError(
                    400,
                    invalid_request_error("Invalid event type filter", field="types"),
                )
            selected.add(candidate)
    if not selected:
        raise ApiError(
            400,
            invalid_request_error("Invalid event type filter", field="types"),
        )
    return selected


@router.get("/api/info")
async def get_server_info(request: Request) -> JSONResponse:
    state = _state(request)
    info = ServerInfo(
        version=state.settings.version,
        pid=os.getpid(),
        hostname=socket.gethostname(),
        urls=[str(request.base_url).rstrip("/")],
        paths=ServerPaths(tmp=state.settings.tmp_path),
    )
    return JSONResponse(content=model_json(info))


@router.get("/api/session")
async def list_sessions(request: Request) -> JSONResponse:
    state = _state(request)
    query = request.query_params

    if query.get("cursor") is not None:
        raise ApiError(
            400,
            invalid_cursor_error("Pagination cursors are not issued by this mock"),
        )

    order = query.get("order", "desc")
    if order not in ("asc", "desc"):
        raise ApiError(
            400,
            invalid_request_error("order must be asc or desc", field="order"),
        )

    limit: int | None = None
    raw_limit = query.get("limit")
    if raw_limit is not None:
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ApiError(
                400,
                invalid_request_error("limit must be an integer", field="limit"),
            ) from None
        if limit < 0:
            raise ApiError(
                400,
                invalid_request_error("limit must be non-negative", field="limit"),
            )

    parent_id: str | None = None
    root_only = False
    raw_parent = query.get("parentID")
    if raw_parent is not None:
        if raw_parent == "null":
            root_only = True
        else:
            if _SESSION_ID_PATTERN.match(raw_parent) is None:
                raise ApiError(
                    400,
                    invalid_request_error(
                        "parentID must be a session ID or 'null'",
                        field="parentID",
                    ),
                )
            parent_id = raw_parent

    archived: bool | None = None
    raw_archived = query.get("archived")
    if raw_archived is not None:
        if raw_archived not in ("true", "false"):
            raise ApiError(
                400,
                invalid_request_error(
                    "archived must be true or false",
                    field="archived",
                ),
            )
        archived = raw_archived == "true"

    sessions = state.list_sessions(
        limit=limit,
        order=order,
        search=query.get("search"),
        parent_id=parent_id,
        root_only=root_only,
        archived=archived,
        directory=query.get("directory"),
        project=query.get("project"),
        subpath=query.get("subpath"),
    )
    return JSONResponse(
        content={
            "data": [model_json(state.session_info(session)) for session in sessions],
            "cursor": {"previous": None, "next": None},
        }
    )


@router.post("/api/session")
async def create_session(request: Request) -> JSONResponse:
    body = await _parse_json_body(request, SessionCreateRequest)
    state = _state(request)
    session = state.create_session(body)
    return JSONResponse(content={"data": model_json(state.session_info(session))})


@router.get("/api/session/active")
async def list_active_sessions(request: Request) -> JSONResponse:
    state = _state(request)
    active = state.active_sessions()
    return JSONResponse(
        content={"data": {session_id: {"type": status} for session_id, status in active.items()}}
    )


@router.get("/api/session/{sessionID}")
async def get_session(sessionID: str, request: Request) -> JSONResponse:
    _require_valid_session_id(sessionID)
    state = _state(request)
    session = state.get_session(sessionID)
    return JSONResponse(content={"data": model_json(state.session_info(session))})


@router.get("/api/session/{sessionID}/message")
async def get_session_messages(sessionID: str, request: Request) -> JSONResponse:
    _require_valid_session_id(sessionID)
    state = _state(request)
    session = state.get_session(sessionID)

    query = request.query_params
    message_type = query.get("type")
    if message_type is not None and message_type not in MESSAGE_TYPE_VALUES:
        raise ApiError(
            400,
            invalid_request_error("Invalid message type", field="type"),
        )
    order = query.get("order", "asc")
    if order not in ("asc", "desc"):
        raise ApiError(
            400,
            invalid_request_error("order must be asc or desc", field="order"),
        )
    if query.get("cursor") is not None:
        raise ApiError(
            400,
            invalid_cursor_error("Pagination cursors are not issued by this mock"),
        )
    limit: int | None = None
    raw_limit = query.get("limit")
    if raw_limit is not None:
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ApiError(
                400,
                invalid_request_error("limit must be an integer", field="limit"),
            ) from None
        if limit < 0:
            raise ApiError(
                400,
                invalid_request_error("limit must be non-negative", field="limit"),
            )

    messages = state.list_messages(
        session,
        message_type=message_type,
        order=order,
        limit=limit,
    )
    return JSONResponse(content=session_messages_response(messages))


@router.post("/api/session/{sessionID}/prompt")
async def submit_prompt(sessionID: str, request: Request) -> JSONResponse:
    _require_valid_session_id(sessionID)
    state = _state(request)
    session = state.get_session(sessionID)
    body = await _parse_json_body(request, PromptRequest)
    item = state.submit_prompt(session, body)
    return JSONResponse(content={"data": model_json(item)})


@router.post("/api/session/{sessionID}/interrupt")
async def interrupt_session(sessionID: str, request: Request) -> JSONResponse:
    _require_valid_session_id(sessionID)
    raw_resume = request.query_params.get("resume")
    if raw_resume is not None and raw_resume not in ("true", "false"):
        raise ApiError(
            400,
            invalid_request_error("resume must be true or false", field="resume"),
        )
    state = _state(request)
    interrupted = await state.interrupt_session(sessionID)
    return JSONResponse(content=model_json(SessionInterruptResponse(interrupted=interrupted)))


@router.get("/api/event")
async def subscribe_events(request: Request) -> StreamingResponse:
    selected_types = _parse_event_types(request)
    state = _state(request)
    queue = state.bus.subscribe()
    connected_event = state.connected_event(state.next_stream_id())

    async def event_generator() -> AsyncIterator[str]:
        try:
            yield format_sse_event(connected_event)
            while True:
                event: dict[str, Any] | None = await queue.get()
                if event is None:
                    break
                if selected_types is not None and event["type"] not in selected_types:
                    continue
                yield format_sse_event(event)
        finally:
            state.bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@admin_router.post("/_mock/scenario")
async def set_scenario(request: Request) -> JSONResponse:
    body = await _parse_json_body(request, ScenarioAdminRequest)
    state = _state(request)
    state.set_scenario(body.scenario, body.session_id)
    return JSONResponse(
        content={
            "scenario": body.scenario.value,
            "session_id": body.session_id,
            "default_scenario": state.default_scenario.value,
            "session_scenarios": state.scenario_overrides(),
        }
    )
