from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_client import (
    HttpOpenCodeClient,
    OpenCodeConnectionError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)

SSE_HEADERS = {"content-type": "text/event-stream"}


class TrackingByteStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        error: BaseException | None = None,
        block_after_first: bool = False,
    ) -> None:
        self._chunks = chunks
        self._error = error
        self._block_after_first = block_after_first
        self._release = asyncio.Event()
        self.blocking = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self._chunks):
            yield chunk
            if self._block_after_first and index == 0:
                self.blocking.set()
                await self._release.wait()
        if self._error is not None:
            raise self._error

    async def aclose(self) -> None:
        self.closed = True
        self._release.set()


def make_client(
    handler: Callable[[httpx.Request], Any],
    **overrides: object,
) -> HttpOpenCodeClient:
    data: dict[str, object] = {
        "id": "mock",
        "base_url": "http://opencode.test",
        "request_timeout_seconds": 2.5,
    }
    data.update(overrides)
    return HttpOpenCodeClient(
        ProjectConfig.model_validate(data),
        transport=httpx.MockTransport(handler),
    )


def event_frame(
    event_id: str,
    event_type: str,
    data: dict[str, Any],
    *,
    created: float | None = None,
    durable: dict[str, Any] | None = None,
    location: dict[str, Any] | None = None,
    multiline: bool = False,
) -> bytes:
    payload: dict[str, Any] = {
        "id": event_id,
        "type": event_type,
        "data": data,
    }
    if created is not None:
        payload["created"] = created
    if durable is not None:
        payload["durable"] = durable
    if location is not None:
        payload["location"] = location

    lines = [f"id: {event_id}", f"event: {event_type}"]
    if multiline:
        lines.extend(f"data: {line}" for line in json.dumps(payload, indent=2).splitlines())
    else:
        lines.append(f"data: {json.dumps(payload, separators=(',', ':'))}")
    return ("\n".join(lines) + "\n\n").encode()


CONNECTED_FRAME = event_frame("evt_1", "server.connected", {"stream": "stream_1"})


async def test_sse_parses_multiple_events_and_extracts_fields() -> None:
    requests: list[httpx.Request] = []
    stream = TrackingByteStream(
        [
            CONNECTED_FRAME,
            b": keepalive\nretry: 1000\n"
            + event_frame(
                "evt_2",
                "session.execution.started",
                {"sessionID": "ses_1"},
                created=10.0,
                durable={"aggregateID": "ses_1", "seq": 0, "version": 1},
                location={"directory": "/tmp/opencode-mock"},
                multiline=True,
            ),
            event_frame(
                "evt_3",
                "session.execution.failed",
                {
                    "sessionID": "ses_1",
                    "error": {"type": "mock_failure", "message": "Mock execution failed"},
                },
                created=11.0,
                durable={"aggregateID": "ses_1", "seq": 1, "version": 1},
                location={"directory": "/tmp/opencode-mock"},
            ),
        ]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    async with make_client(handler) as client:
        events = [event async for event in client.subscribe_events()]

    assert [event.type for event in events] == [
        "server.connected",
        "session.execution.started",
        "session.execution.failed",
    ]
    assert [event.id for event in events] == ["evt_1", "evt_2", "evt_3"]
    assert events[0].session_id is None
    assert events[0].error is None
    assert events[0].data == {"stream": "stream_1"}

    started = events[1]
    assert started.session_id == "ses_1"
    assert started.created == 10.0
    assert started.durable is not None
    assert started.durable.aggregate_id == "ses_1"
    assert started.durable.seq == 0
    assert started.durable.version == 1
    assert started.location is not None
    assert started.location.directory == "/tmp/opencode-mock"

    failed = events[2]
    assert failed.session_id == "ses_1"
    assert failed.error == {
        "type": "mock_failure",
        "message": "Mock execution failed",
    }
    assert stream.closed

    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/api/event"
    assert request.url.query == b""
    assert request.headers["accept"] == "text/event-stream"
    timeout = request.extensions["timeout"]
    assert timeout == {
        "connect": 2.5,
        "read": None,
        "write": 2.5,
        "pool": 2.5,
    }


async def test_sse_multiple_events_in_one_chunk_and_split_across_chunks() -> None:
    first_two = CONNECTED_FRAME + event_frame(
        "evt_2",
        "session.created",
        {"sessionID": "ses_1", "title": "Created"},
        created=10.0,
        durable={"aggregateID": "ses_1", "seq": 0, "version": 1},
    )
    split_at = len(first_two) - 5
    streams = TrackingByteStream(
        [
            b": heartbeat\n\n",
            first_two[:split_at],
            first_two[split_at:],
            event_frame(
                "evt_3",
                "session.execution.started",
                {"sessionID": "ses_1"},
                created=11.0,
                durable={"aggregateID": "ses_1", "seq": 1, "version": 1},
            ),
        ]
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=streams)

    async with make_client(handler) as client:
        events = [event async for event in client.subscribe_events()]

    assert [event.type for event in events] == [
        "server.connected",
        "session.created",
        "session.execution.started",
    ]
    assert [event.id for event in events] == ["evt_1", "evt_2", "evt_3"]
    assert streams.closed


async def test_sse_types_argument_does_not_send_filter_query() -> None:
    requests: list[httpx.Request] = []
    stream = TrackingByteStream([CONNECTED_FRAME])

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    async with make_client(handler) as client:
        events = [
            event
            async for event in client.subscribe_events(
                types=["session.execution.succeeded", "session.idle"]
            )
        ]

    assert [event.type for event in events] == ["server.connected"]
    assert requests[0].url.path == "/api/event"
    assert requests[0].url.query == b""
    assert stream.closed


async def test_sse_http_400_preserves_sanitized_rejected_filter_value() -> None:
    rejected = "session.created,session.execution.started"
    body = {
        "_tag": "InvalidRequestError",
        "message": (
            f'Expected "location.shutdown" | ... | "session.created" | ...; received {rejected!r}'
        ),
        "field": "types",
        "value": rejected,
    }
    stream = TrackingByteStream([json.dumps(body).encode()])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeHTTPError) as exc_info:
            async for _event in client.subscribe_events():
                pass

    error = exc_info.value
    assert error.status_code == 400
    assert error.tag == "InvalidRequestError"
    assert error.path == "/api/event"
    assert "Expected" in error.message
    assert rejected in error.message
    assert error.body == body
    assert "session.created,session.execution.started" in str(error)
    assert stream.closed


async def test_sse_generator_close_closes_response() -> None:
    stream = TrackingByteStream([CONNECTED_FRAME], block_after_first=True)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    async with make_client(handler) as client:
        generator = client.subscribe_events()
        first = await anext(generator)
        assert first.type == "server.connected"
        assert not stream.closed
        await generator.aclose()

    assert stream.closed


async def test_sse_cancellation_propagates_and_closes_response() -> None:
    stream = TrackingByteStream([CONNECTED_FRAME], block_after_first=True)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    events: list[str] = []

    async def consume() -> None:
        async with make_client(handler) as client:
            async for event in client.subscribe_events():
                events.append(event.type)

    task = asyncio.create_task(consume())
    await asyncio.wait_for(stream.blocking.wait(), timeout=2.0)
    assert events == ["server.connected"]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stream.closed


@pytest.mark.parametrize(
    "frame",
    [
        b"id: evt_1\nevent: server.connected\ndata: {not-json\n\n",
        b"id: evt_1\nevent: server.connected\ndata: []\n\n",
        b'id: evt_1\nevent: server.connected\ndata: {"id":"evt_1","data":{}}\n\n',
        event_frame("evt_1", "server.connected", {"stream": "stream_1"}).replace(
            b"event: server.connected", b"event: session.idle"
        ),
        event_frame("evt_1", "server.connected", {"stream": "stream_1"}).replace(
            b"id: evt_1", b"id: evt_2"
        ),
        b"id: evt_1\nevent: server.connected\ndata: {}\n",
    ],
)
async def test_sse_malformed_frames_raise_protocol_error_and_close(
    frame: bytes,
) -> None:
    stream = TrackingByteStream([frame])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeProtocolError):
            async for _event in client.subscribe_events():
                pass

    assert stream.closed


async def test_sse_wrong_content_type_raises_protocol_error_and_closes() -> None:
    stream = TrackingByteStream([CONNECTED_FRAME])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeProtocolError):
            async for _event in client.subscribe_events():
                pass

    assert stream.closed


async def test_sse_http_error_preserves_status_and_tag_and_closes() -> None:
    body = {
        "_tag": "InvalidRequestError",
        "message": "Invalid event type filter",
        "field": "types",
    }
    stream = TrackingByteStream([json.dumps(body).encode()])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeHTTPError) as exc_info:
            async for _event in client.subscribe_events(types=["bogus"]):
                pass

    error = exc_info.value
    assert error.status_code == 400
    assert error.tag == "InvalidRequestError"
    assert error.message == "Invalid event type filter"
    assert error.path == "/api/event"
    assert stream.closed


async def test_sse_stream_disconnect_raises_connection_error_and_closes() -> None:
    stream = TrackingByteStream([CONNECTED_FRAME], error=httpx.ReadError("connection lost"))

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=stream)

    async with make_client(handler) as client:
        generator = client.subscribe_events()
        first = await anext(generator)
        assert first.type == "server.connected"
        with pytest.raises(OpenCodeConnectionError):
            await anext(generator)

    assert stream.closed


async def test_sse_connect_timeout_raises_timeout_error() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timed out")

    async with make_client(handler) as client:
        generator = client.subscribe_events()
        with pytest.raises(OpenCodeTimeoutError):
            await anext(generator)
