from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_client import (
    HttpOpenCodeClient,
    OpenCodeConnectionError,
    OpenCodeError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.opencode_models import (
    AssistantMessage,
    IdleMessage,
    InboxUser,
    ServerInfo,
    SessionInfo,
    SessionMessages,
)

PASSWORD = "opencode-secret-password"


def make_project(**overrides: object) -> ProjectConfig:
    data: dict[str, object] = {
        "id": "mock",
        "base_url": "http://opencode.test",
        "request_timeout_seconds": 2.5,
    }
    data.update(overrides)
    return ProjectConfig.model_validate(data)


def make_client(
    handler: Callable[[httpx.Request], Any],
    **project_overrides: object,
) -> HttpOpenCodeClient:
    return HttpOpenCodeClient(
        make_project(**project_overrides),
        transport=httpx.MockTransport(handler),
    )


def server_info_payload(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": "2.6.7",
        "pid": 4321,
        "hostname": "opencode-host",
        "urls": ["http://opencode.test"],
        "paths": {"tmp": "/tmp/opencode"},
        "capabilities": {"persistentPty": True},
    }
    payload.update(overrides)
    return payload


def session_info_payload(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "ses_1",
        "projectID": "mock_project",
        "cost": 0.0,
        "tokens": {
            "input": 0.0,
            "output": 0.0,
            "reasoning": 0.0,
            "cache": {"read": 0.0, "write": 0.0},
        },
        "time": {"created": 1.0, "updated": 2.0},
        "location": {"directory": "/tmp/opencode-mock"},
        "title": "Demo",
    }
    payload.update(overrides)
    return payload


def inbox_payload(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "msg_1",
        "sessionID": "ses_1",
        "time": {"created": 10.0},
        "type": "user",
        "payload": {"text": "hello"},
        "delivery": "steer",
    }
    payload.update(overrides)
    return payload


def messages_payload() -> dict[str, Any]:
    return {
        "data": [
            {
                "id": "msg_1",
                "time": {"created": 1.0},
                "type": "user",
                "text": "hello",
            },
            {
                "id": "msg_2",
                "time": {"created": 2.0},
                "type": "assistant",
                "agent": "mock-agent",
                "model": {"id": "mock-model", "providerID": "mock"},
                "content": [{"type": "text", "text": "Mock reply: hello"}],
                "finish": "stop",
            },
            {
                "id": "msg_3",
                "time": {"created": 3.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ],
        "cursor": {"previous": None, "next": None},
    }


async def test_get_server_info_request_and_response() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(200, json=server_info_payload())

    async with make_client(handler) as client:
        info = await client.get_server_info()

    assert isinstance(info, ServerInfo)
    assert info.version == "2.6.7"
    assert info.pid == 4321
    assert info.hostname == "opencode-host"
    assert info.urls == ["http://opencode.test"]
    assert info.paths.tmp == "/tmp/opencode"
    assert info.capabilities == {"persistentPty": True}

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == "http://opencode.test/api/info"
    assert request.content == b""
    assert "authorization" not in request.headers


async def test_get_server_info_accepts_missing_optional_fields() -> None:
    payload = {
        "version": "2.6.7",
        "pid": 1,
        "urls": [],
        "paths": {"tmp": "/tmp"},
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with make_client(handler) as client:
        info = await client.get_server_info()

    assert info.hostname is None
    assert info.capabilities is None


async def test_create_session_request_bodies_and_parsing() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(200, json={"data": session_info_payload()})

    async with make_client(handler) as client:
        untitled = await client.create_session()
        titled = await client.create_session(title="Demo")

    assert isinstance(untitled, SessionInfo)
    assert untitled.id == "ses_1"
    assert untitled.project_id == "mock_project"
    assert untitled.title == "Demo"
    assert untitled.outcome is None
    assert isinstance(titled, SessionInfo)

    assert [request.method for request in requests] == ["POST", "POST"]
    assert [request.url.path for request in requests] == ["/api/session", "/api/session"]
    assert [json.loads(request.content) for request in requests] == [
        {},
        {"title": "Demo"},
    ]


async def test_get_session_path_and_outcome_parsing() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(
            200,
            json={"data": session_info_payload(outcome="succeeded")},
        )

    async with make_client(handler) as client:
        session = await client.get_session("ses_1")

    assert session.id == "ses_1"
    assert session.outcome == "succeeded"
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/session/ses_1"
    assert requests[0].content == b""


async def test_send_prompt_uses_exact_text_body_and_returns_acceptance() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(200, json={"data": inbox_payload()})

    async with make_client(handler) as client:
        accepted = await client.send_prompt("ses_1", "hello")

    assert isinstance(accepted, InboxUser)
    assert accepted.id == "msg_1"
    assert accepted.session_id == "ses_1"
    assert accepted.payload.text == "hello"
    assert accepted.delivery == "steer"

    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == "/api/session/ses_1/prompt"
    assert json.loads(request.content) == {"text": "hello"}
    assert request.headers["content-type"] == "application/json"


async def test_get_messages_parses_typed_messages_and_extracts_reply() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(200, json=messages_payload())

    async with make_client(handler) as client:
        messages = await client.get_messages("ses_1")

    assert isinstance(messages, SessionMessages)
    assert messages.cursor.previous is None
    assert messages.cursor.next is None
    assert messages.assistant_texts == ["Mock reply: hello"]
    assert isinstance(messages.data[1], AssistantMessage)
    idle = messages.latest_idle
    assert isinstance(idle, IdleMessage)
    assert idle.outcome == "succeeded"
    assert idle.error is None

    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/api/session/ses_1/message"
    assert request.url.query == b""


async def test_get_messages_parses_idle_error_and_multiple_text_parts() -> None:
    payload = {
        "data": [
            {
                "id": "msg_1",
                "time": {"created": 1.0},
                "type": "assistant",
                "agent": "mock-agent",
                "model": {"id": "mock-model", "providerID": "mock"},
                "content": [
                    {"type": "text", "text": "part one "},
                    {"type": "text", "text": "part two"},
                ],
            },
            {
                "id": "msg_2",
                "time": {"created": 2.0},
                "type": "idle",
                "outcome": "failed",
                "error": {"type": "mock_failure", "message": "Mock execution failed"},
            },
        ],
        "cursor": {"previous": None, "next": None},
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with make_client(handler) as client:
        messages = await client.get_messages("ses_1")

    assert messages.assistant_texts == ["part one part two"]
    idle = messages.latest_idle
    assert idle is not None
    assert idle.outcome == "failed"
    assert idle.error is not None
    assert idle.error.type == "mock_failure"
    assert idle.error.message == "Mock execution failed"


async def test_interrupt_returns_direct_boolean_and_sends_resume_query() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        resume = request.url.params.get("resume")
        interrupted = resume != "false"
        return httpx.Response(200, json={"interrupted": interrupted})

    async with make_client(handler) as client:
        stopped = await client.interrupt("ses_1")
        resumed = await client.interrupt("ses_1", resume=True)
        not_resumed = await client.interrupt("ses_1", resume=False)

    assert stopped is True
    assert resumed is True
    assert not_resumed is False

    assert all(request.method == "POST" for request in requests)
    assert [request.url.path for request in requests] == [
        "/api/session/ses_1/interrupt",
        "/api/session/ses_1/interrupt",
        "/api/session/ses_1/interrupt",
    ]
    assert [request.url.params.get("resume") for request in requests] == [
        None,
        "true",
        "false",
    ]
    assert all(request.content == b"" for request in requests)


async def test_basic_auth_header_present_only_when_configured() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(200, json=server_info_payload())

    with_auth = make_client(
        handler,
        username="opencode-user",
        password=PASSWORD,
    )
    async with with_auth as client:
        await client.get_server_info()
    assert PASSWORD not in repr(with_auth)

    without_auth = make_client(handler)
    async with without_auth as client:
        await client.get_server_info()

    encoded = base64.b64encode(f"opencode-user:{PASSWORD}".encode()).decode()
    assert requests[0].headers["authorization"] == f"Basic {encoded}"
    assert "authorization" not in requests[1].headers


async def test_request_timeout_uses_project_configuration() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=server_info_payload())

    async with make_client(handler, request_timeout_seconds=3.75) as client:
        await client.get_server_info()

    timeout = requests[0].extensions["timeout"]
    assert timeout == {
        "connect": 3.75,
        "read": 3.75,
        "write": 3.75,
        "pool": 3.75,
    }


@pytest.mark.parametrize(
    ("status_code", "tag", "message"),
    [
        (400, "InvalidRequestError", "invalid request"),
        (401, "UnauthorizedError", "authentication required"),
        (404, "SessionNotFoundError", "session missing"),
        (409, "ConflictError", "session busy"),
        (500, "UnknownError", "internal failure"),
    ],
)
async def test_http_errors_preserve_status_tag_and_message(
    status_code: int,
    tag: str,
    message: str,
) -> None:
    body = {"_tag": tag, "message": message, "field": "sessionID"}

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeHTTPError) as exc_info:
            await client.get_server_info()

    error = exc_info.value
    assert isinstance(error, OpenCodeError)
    assert error.status_code == status_code
    assert error.tag == tag
    assert error.message == message
    assert error.body == body
    assert error.method == "GET"
    assert error.path == "/api/info"
    assert str(status_code) in str(error)
    assert tag in str(error)


async def test_http_error_with_non_json_body_still_preserves_status() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            content=b"<html>bad gateway</html>",
            headers={"content-type": "text/html"},
        )

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeHTTPError) as exc_info:
            await client.get_server_info()

    error = exc_info.value
    assert error.status_code == 502
    assert error.tag is None
    assert error.body is None
    assert error.message
    assert "<html>" not in str(error)


async def test_malformed_success_responses_raise_protocol_error() -> None:
    async def invalid_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{")

    async def json_list(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    async def missing_data(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": {}})

    async def incomplete_session(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"id": "ses_1"}})

    async def missing_cursor(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    async def malformed_interrupt(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"interrupted": "yes"})

    async with make_client(invalid_json) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.get_server_info()
    async with make_client(json_list) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.get_server_info()
    async with make_client(missing_data) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.create_session()
    async with make_client(incomplete_session) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.get_session("ses_1")
    async with make_client(missing_cursor) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.get_messages("ses_1")
    async with make_client(missing_data) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.send_prompt("ses_1", "hello")
    async with make_client(malformed_interrupt) as client:
        with pytest.raises(OpenCodeProtocolError):
            await client.interrupt("ses_1")


async def test_connection_and_timeout_errors_are_distinct() -> None:
    async def connect_failure(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async with make_client(connect_failure) as client:
        with pytest.raises(OpenCodeConnectionError) as connect_info:
            await client.get_server_info()
    assert isinstance(connect_info.value, OpenCodeError)
    assert isinstance(connect_info.value.__cause__, httpx.ConnectError)

    async with make_client(timeout) as client:
        with pytest.raises(OpenCodeTimeoutError) as timeout_info:
            await client.get_server_info()
    assert isinstance(timeout_info.value, OpenCodeError)
    assert isinstance(timeout_info.value.__cause__, httpx.ReadTimeout)


async def test_credentials_never_appear_in_repr_or_exception_messages() -> None:
    async def unauthorized(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"_tag": "UnauthorizedError", "message": "authentication required"},
        )

    async def connection_failure(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("failed")

    async def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f'{{"secret": "{PASSWORD}"'.encode())

    async with make_client(unauthorized, username="user", password=PASSWORD) as client:
        assert PASSWORD not in repr(client)
        with pytest.raises(OpenCodeHTTPError) as http_info:
            await client.get_server_info()
    assert PASSWORD not in str(http_info.value)
    assert PASSWORD not in repr(http_info.value)

    async with make_client(
        connection_failure,
        username="user",
        password=PASSWORD,
    ) as client:
        with pytest.raises(OpenCodeConnectionError) as connection_info:
            await client.get_server_info()
    assert PASSWORD not in str(connection_info.value)
    assert PASSWORD not in repr(connection_info.value)

    async with make_client(malformed, username="user", password=PASSWORD) as client:
        with pytest.raises(OpenCodeProtocolError) as protocol_info:
            await client.get_server_info()
    assert PASSWORD not in str(protocol_info.value)
    assert PASSWORD not in repr(protocol_info.value)
