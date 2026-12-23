"""Shared test helpers and contract shape assertions."""

from __future__ import annotations

import asyncio
import json
import re
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn

from opencode_mock.config import Settings
from opencode_mock.main import create_app

SESSION_ID_RE = re.compile(r"^ses")
MESSAGE_ID_RE = re.compile(r"^msg_")
EVENT_ID_RE = re.compile(r"^evt_")

SESSION_INFO_REQUIRED = {"id", "projectID", "cost", "tokens", "time", "location"}
SESSION_INFO_ALLOWED = SESSION_INFO_REQUIRED | {
    "parentID",
    "fork",
    "agent",
    "model",
    "outcome",
    "title",
    "subpath",
    "metadata",
    "permissions",
    "revert",
}


def fast_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "success_delay": 0.02,
        "failure_delay": 0.02,
        "slow_delay": 0.15,
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def api_client(
    settings: Settings | None = None,
    *,
    enable_admin: bool | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    app = create_app(settings, enable_admin=enable_admin)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://mock.test",
        ) as client:
            yield client, app


@asynccontextmanager
async def running_mock(
    settings: Settings | None = None,
    *,
    enable_admin: bool | None = None,
) -> AsyncIterator[tuple[Any, str]]:
    app = create_app(settings, enable_admin=enable_admin)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="critical",
        access_log=False,
        lifespan="on",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5.0):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        yield app, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def assert_error(
    response: httpx.Response,
    status: int,
    tag: str,
    **expected: Any,
) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["_tag"] == tag
    assert isinstance(body["message"], str)
    keys = set(body)
    if tag == "SessionNotFoundError":
        assert keys == {"_tag", "sessionID", "message"}
        assert isinstance(body["sessionID"], str)
    elif tag == "InvalidRequestError":
        assert {"_tag", "message"} <= keys <= {"_tag", "message", "kind", "field"}
    elif tag == "ConflictError":
        assert {"_tag", "message"} <= keys <= {"_tag", "message", "resource"}
    elif tag == "InvalidCursorError":
        assert keys == {"_tag", "message"}
    else:
        raise AssertionError(f"Unexpected error tag: {tag}")
    for key, value in expected.items():
        assert body.get(key) == value
    return body


def assert_model_ref(model: Any) -> None:
    assert isinstance(model, dict)
    assert {"id", "providerID"} <= set(model) <= {"id", "providerID", "variant"}
    assert isinstance(model["id"], str)
    assert isinstance(model["providerID"], str)
    if "variant" in model:
        assert isinstance(model["variant"], str)


def assert_structured_error(error: Any) -> None:
    assert isinstance(error, dict)
    assert (
        {"type", "message"}
        <= set(error)
        <= {
            "type",
            "message",
            "status",
            "response",
            "retryAfterMs",
        }
    )
    assert isinstance(error["type"], str)
    assert isinstance(error["message"], str)
    if "status" in error:
        assert isinstance(error["status"], int)
        assert 100 <= error["status"] <= 599
    if "response" in error:
        assert set(error["response"]) == {"body"}
        assert isinstance(error["response"]["body"], str)
    if "retryAfterMs" in error:
        assert isinstance(error["retryAfterMs"], int)
        assert error["retryAfterMs"] >= 0


def assert_location_ref(location: Any, *, exact: bool = False) -> None:
    assert isinstance(location, dict)
    if exact:
        assert set(location) == {"directory"}
    else:
        assert {"directory"} <= set(location) <= {"directory", "workspaceID"}
    assert isinstance(location["directory"], str)


def assert_session_info(data: Any) -> None:
    assert isinstance(data, dict)
    assert SESSION_INFO_REQUIRED <= set(data) <= SESSION_INFO_ALLOWED
    assert SESSION_ID_RE.match(data["id"])
    assert isinstance(data["projectID"], str)
    assert isinstance(data["cost"], (int, float)) and not isinstance(data["cost"], bool)
    tokens = data["tokens"]
    assert set(tokens) == {"input", "output", "reasoning", "cache"}
    for key in ("input", "output", "reasoning"):
        assert isinstance(tokens[key], (int, float))
    assert set(tokens["cache"]) == {"read", "write"}
    assert isinstance(tokens["cache"]["read"], (int, float))
    assert isinstance(tokens["cache"]["write"], (int, float))
    time_info = data["time"]
    assert (
        {"created", "updated"}
        <= set(time_info)
        <= {
            "created",
            "updated",
            "busy",
            "idle",
            "viewed",
            "archived",
        }
    )
    assert isinstance(time_info["created"], (int, float))
    assert isinstance(time_info["updated"], (int, float))
    assert_location_ref(data["location"], exact=True)
    if "parentID" in data:
        assert SESSION_ID_RE.match(data["parentID"])
    if "agent" in data:
        assert isinstance(data["agent"], str)
    if "model" in data:
        assert_model_ref(data["model"])
    if "outcome" in data:
        assert data["outcome"] in {"succeeded", "failed", "interrupted"}
    if "title" in data:
        assert isinstance(data["title"], str)
    if "metadata" in data:
        assert isinstance(data["metadata"], dict)
    if "permissions" in data:
        assert isinstance(data["permissions"], list)
        for rule in data["permissions"]:
            assert set(rule) == {"action", "resource", "effect"}
            assert rule["effect"] in {"allow", "deny", "ask"}


def assert_inbox_payload(payload: Any) -> None:
    assert isinstance(payload, dict)
    assert {"text"} <= set(payload) <= {"text", "files", "agents", "skills", "metadata"}
    assert isinstance(payload["text"], str)
    if "metadata" in payload:
        assert isinstance(payload["metadata"], dict)


def assert_inbox_user(data: Any, session_id: str) -> None:
    assert isinstance(data, dict)
    required = {"id", "sessionID", "time", "type", "payload", "delivery"}
    assert set(data) == required
    assert MESSAGE_ID_RE.match(data["id"])
    assert data["sessionID"] == session_id
    assert set(data["time"]) == {"created"}
    assert isinstance(data["time"]["created"], (int, float))
    assert data["type"] == "user"
    assert_inbox_payload(data["payload"])
    assert data["delivery"] in {"steer", "queue"}


def assert_message(message: Any) -> None:
    assert isinstance(message, dict)
    assert MESSAGE_ID_RE.match(message["id"])
    assert isinstance(message.get("time"), dict)
    assert isinstance(message["time"].get("created"), (int, float))
    if "metadata" in message:
        assert isinstance(message["metadata"], dict)
    message_type = message["type"]
    if message_type == "user":
        assert (
            {"id", "time", "text", "type"}
            <= set(message)
            <= {
                "id",
                "metadata",
                "time",
                "text",
                "files",
                "agents",
                "skills",
                "type",
            }
        )
        assert set(message["time"]) == {"created"}
        assert isinstance(message["text"], str)
        for key in ("files", "agents", "skills"):
            if key in message:
                assert isinstance(message[key], list)
    elif message_type == "assistant":
        assert (
            {"id", "time", "type", "agent", "model", "content"}
            <= set(message)
            <= {
                "id",
                "metadata",
                "time",
                "type",
                "agent",
                "model",
                "credentialID",
                "content",
                "snapshot",
                "finish",
                "rawFinish",
                "native",
                "cost",
                "tokens",
                "error",
                "retry",
            }
        )
        assert (
            {"created"}
            <= set(message["time"])
            <= {
                "created",
                "firstToken",
                "streamed",
                "completed",
            }
        )
        assert isinstance(message["agent"], str)
        assert_model_ref(message["model"])
        assert isinstance(message["content"], list) and message["content"]
        for part in message["content"]:
            assert isinstance(part, dict)
            assert part["type"] == "text"
            assert {"type", "text"} <= set(part) <= {"type", "text", "native"}
            assert isinstance(part["text"], str)
        if "finish" in message:
            assert message["finish"] in {
                "stop",
                "length",
                "tool-calls",
                "content-filter",
                "error",
                "unknown",
            }
        if "error" in message:
            assert_structured_error(message["error"])
    elif message_type == "idle":
        assert (
            {"id", "time", "type", "outcome"}
            <= set(message)
            <= {
                "id",
                "metadata",
                "time",
                "type",
                "outcome",
                "error",
            }
        )
        assert set(message["time"]) == {"created"}
        assert message["outcome"] in {"succeeded", "failed", "interrupted"}
        if "error" in message:
            assert_structured_error(message["error"])
    else:
        raise AssertionError(f"Unexpected message type in mock output: {message_type}")


def assert_messages_response(body: Any) -> None:
    assert set(body) == {"data", "cursor"}
    assert body["cursor"] == {"previous": None, "next": None}
    assert isinstance(body["data"], list)
    for message in body["data"]:
        assert_message(message)


def assert_durable(durable: Any, session_id: str) -> None:
    assert isinstance(durable, dict)
    assert set(durable) == {"aggregateID", "seq", "version"}
    assert durable["aggregateID"] == session_id
    assert isinstance(durable["seq"], int) and not isinstance(durable["seq"], bool)
    assert durable["seq"] >= 0
    assert durable["version"] == 1


def assert_event(envelope: Any) -> None:
    assert isinstance(envelope, dict)
    assert set(envelope) == {"id", "event", "data"}
    wire_id = envelope["id"]
    wire_type = envelope["event"]
    v2 = envelope["data"]
    assert isinstance(wire_id, str) and EVENT_ID_RE.match(wire_id)
    assert isinstance(wire_type, str)
    assert isinstance(v2, dict)
    assert v2["id"] == wire_id
    assert v2["type"] == wire_type
    assert isinstance(v2["data"], dict)

    if wire_type == "server.connected":
        assert (
            {"id", "type", "data"}
            <= set(v2)
            <= {
                "id",
                "metadata",
                "location",
                "type",
                "data",
            }
        )
        assert set(v2["data"]) <= {"stream"}
        if "stream" in v2["data"]:
            assert v2["data"]["stream"] is None or isinstance(v2["data"]["stream"], str)
        return

    assert "created" in v2
    assert isinstance(v2["created"], (int, float))
    assert (
        {"id", "created", "type", "data"}
        <= set(v2)
        <= {
            "id",
            "created",
            "metadata",
            "type",
            "durable",
            "location",
            "data",
        }
    )
    if "location" in v2:
        assert_location_ref(v2["location"])
    if "metadata" in v2:
        assert isinstance(v2["metadata"], dict)
    inner = v2["data"]

    if wire_type == "session.idle":
        assert set(v2) <= {
            "id",
            "created",
            "metadata",
            "type",
            "location",
            "data",
        }
        assert set(inner) == {"sessionID"}
        assert SESSION_ID_RE.match(inner["sessionID"])
        return

    assert "durable" in v2, f"{wire_type} requires durable"
    session_id = inner["sessionID"]
    assert SESSION_ID_RE.match(session_id)
    assert_durable(v2["durable"], session_id)

    if wire_type == "session.created":
        assert (
            {"sessionID", "projectID", "location", "slug", "version"}
            <= set(inner)
            <= {
                "sessionID",
                "projectID",
                "location",
                "subpath",
                "parentID",
                "slug",
                "title",
                "agent",
                "model",
                "metadata",
                "permissions",
                "version",
            }
        )
        assert isinstance(inner["projectID"], str)
        assert_location_ref(inner["location"])
        assert isinstance(inner["slug"], str)
        assert isinstance(inner["version"], str)
        if "model" in inner:
            assert_model_ref(inner["model"])
        if "parentID" in inner:
            assert SESSION_ID_RE.match(inner["parentID"])
        if "metadata" in inner:
            assert isinstance(inner["metadata"], dict)
    elif wire_type == "session.inbox.enqueued":
        assert set(inner) == {"sessionID", "inboxID", "item"}
        assert MESSAGE_ID_RE.match(inner["inboxID"])
        item = inner["item"]
        assert isinstance(item, dict)
        assert set(item) == {"type", "payload", "delivery"}
        assert item["type"] == "user"
        assert item["delivery"] in {"steer", "queue"}
        assert_inbox_payload(item["payload"])
    elif wire_type == "session.inbox.delivered":
        assert set(inner) == {"sessionID", "inboxID"}
        assert MESSAGE_ID_RE.match(inner["inboxID"])
    elif wire_type in {"session.execution.started", "session.execution.succeeded"}:
        assert set(inner) == {"sessionID"}
    elif wire_type == "session.execution.failed":
        assert set(inner) == {"sessionID", "error"}
        assert_structured_error(inner["error"])
    elif wire_type == "session.execution.interrupted":
        assert set(inner) == {"sessionID", "reason"}
        assert inner["reason"] in {"user", "shutdown", "superseded", "inactivity"}
    else:
        raise AssertionError(f"Unexpected event type emitted by mock: {wire_type}")


async def next_sse_event(lines: AsyncIterator[str]) -> dict[str, Any]:
    event_id: str | None = None
    event_name: str | None = None
    data_lines: list[str] = []
    async for line in lines:
        if line == "":
            if event_name is None and event_id is None and not data_lines:
                continue
            assert event_name is not None
            assert event_id is not None
            assert len(data_lines) == 1, "mock emits one JSON data line per SSE event"
            envelope = {
                "id": event_id,
                "event": event_name,
                "data": json.loads(data_lines[0]),
            }
            assert_event(envelope)
            return envelope
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        assert separator == ":", f"Malformed SSE line: {line!r}"
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            assert event_id is None
            event_id = value
        elif field == "event":
            assert event_name is None
            event_name = value
        elif field == "data":
            data_lines.append(value)
        else:
            raise AssertionError(f"Unexpected SSE field: {line!r}")
    raise AssertionError("SSE stream ended before a complete event")


async def collect_events_until(
    lines: AsyncIterator[str],
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with asyncio.timeout(timeout_s):
        while True:
            event = await next_sse_event(lines)
            events.append(event)
            if predicate(event):
                return events


async def collect_until_idle(
    lines: AsyncIterator[str],
    *,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]]:
    return await collect_events_until(
        lines,
        lambda event: event["event"] == "session.idle",
        timeout_s=timeout_s,
    )


async def create_session(client: httpx.AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/session", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data"}
    assert_session_info(body["data"])
    return body["data"]


async def get_session_info(
    client: httpx.AsyncClient,
    session_id: str,
) -> dict[str, Any]:
    response = await client.get(f"/api/session/{session_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data"}
    assert_session_info(body["data"])
    return body["data"]


async def prompt_session(
    client: httpx.AsyncClient,
    session_id: str,
    text: str,
    **payload: Any,
) -> dict[str, Any]:
    response = await client.post(
        f"/api/session/{session_id}/prompt",
        json={"text": text, **payload},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data"}
    assert_inbox_user(body["data"], session_id)
    return body["data"]


async def get_messages(
    client: httpx.AsyncClient,
    session_id: str,
    **params: Any,
) -> dict[str, Any]:
    response = await client.get(
        f"/api/session/{session_id}/message",
        params=params,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert_messages_response(body)
    return body


async def wait_for_idle(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    idle_count: int = 1,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]]:
    async with asyncio.timeout(timeout_s):
        while True:
            body = await get_messages(client, session_id)
            messages = body["data"]
            if sum(1 for message in messages if message["type"] == "idle") >= idle_count:
                return messages
            await asyncio.sleep(0.01)
