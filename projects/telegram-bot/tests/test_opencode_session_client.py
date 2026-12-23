from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_client import HttpOpenCodeClient
from telegram_supervisor.opencode_errors import OpenCodeProtocolError
from telegram_supervisor.opencode_models import (
    AssistantMessage,
    SessionList,
    SessionMessages,
)


def make_client(handler: Any) -> HttpOpenCodeClient:
    project = ProjectConfig(id="blender", base_url="http://opencode.test")
    return HttpOpenCodeClient(project, transport=httpx.MockTransport(handler))


def session_payload(session_id: str = "ses_1", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": session_id,
        "projectID": "project_1",
        "cost": 0.0,
        "tokens": {
            "input": 1.0,
            "output": 2.0,
            "reasoning": 0.0,
            "cache": {"read": 0.0, "write": 0.0},
        },
        "time": {"created": 100.0, "updated": 200.0},
        "location": {"directory": "/workspace"},
        "title": "Configure Blender MCP",
        "agent": "build",
        "model": {"id": "model", "providerID": "provider"},
    }
    payload.update(overrides)
    return payload


async def test_list_sessions_uses_contract_query_params_and_parses_response() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    session_payload("ses_new", outcome="succeeded"),
                    session_payload("ses_old", title="Older"),
                ],
                "cursor": {"previous": None, "next": None},
            },
        )

    async with make_client(handler) as client:
        sessions = await client.list_sessions(
            limit=5,
            order="desc",
            search="Blender",
            parent_id="null",
            archived=False,
            directory="/workspace",
            project="project_1",
            subpath=None,
        )

    assert isinstance(sessions, SessionList)
    assert [session.id for session in sessions.data] == ["ses_new", "ses_old"]
    assert sessions.data[0].outcome == "succeeded"
    assert sessions.cursor.next is None

    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/api/session"
    assert request.url.params["limit"] == "5"
    assert request.url.params["order"] == "desc"
    assert request.url.params["search"] == "Blender"
    assert request.url.params["parentID"] == "null"
    assert request.url.params["archived"] == "false"
    assert request.url.params["directory"] == "/workspace"
    assert request.url.params["project"] == "project_1"
    assert "subpath" not in request.url.params


async def test_get_active_sessions_uses_contract_endpoint_and_parses_map() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(
            200,
            json={"data": {"ses_active": {"type": "running"}}},
        )

    async with make_client(handler) as client:
        active = await client.get_active_sessions()
        alias = await client.list_active_sessions()

    assert active == {"ses_active": "running"}
    assert alias == {"ses_active": "running"}
    assert [request.url.path for request in requests] == [
        "/api/session/active",
        "/api/session/active",
    ]

    async def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"ses_1": {"state": "running"}}})

    async with make_client(malformed) as client:
        with pytest.raises(OpenCodeProtocolError) as exc_info:
            await client.get_active_sessions()
    message = str(exc_info.value)
    assert "active sessions response" in message
    assert "type" in message
    assert "GET /api/session/active" in message


async def test_list_sessions_empty_response_and_malformed_response() -> None:
    async def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [], "cursor": {"previous": None, "next": None}},
        )

    async with make_client(empty) as client:
        sessions = await client.list_sessions()
    assert sessions.data == []

    async def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    async with make_client(malformed) as client:
        with pytest.raises(OpenCodeProtocolError) as exc_info:
            await client.list_sessions()
    assert "session list response" in str(exc_info.value)
    assert "cursor" in str(exc_info.value)


async def test_get_messages_supports_limit_order_type_and_cursor_queries() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        return httpx.Response(
            200,
            json={"data": [], "cursor": {"previous": None, "next": None}},
        )

    async with make_client(handler) as client:
        await client.get_messages(
            "ses_1",
            limit=3,
            order="desc",
            message_type="assistant",
            cursor="cursor_1",
        )

    params = requests[0].url.params
    assert requests[0].url.path == "/api/session/ses_1/message"
    assert params["limit"] == "3"
    assert params["order"] == "desc"
    assert params["type"] == "assistant"
    assert params["cursor"] == "cursor_1"


async def test_get_messages_parses_reasoning_tool_file_and_unsupported_blocks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {
        "data": [
            {
                "id": "msg_1",
                "time": {"created": 1.0},
                "type": "assistant",
                "agent": "build",
                "model": {"id": "model", "providerID": "provider"},
                "content": [
                    {"type": "reasoning", "text": "Thinking"},
                    {
                        "type": "tool",
                        "id": "tool_1",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest"},
                            "content": [
                                {"type": "text", "text": "3 passed"},
                                {
                                    "type": "file",
                                    "uri": "file:///tmp/out.png",
                                    "mime": "image/png",
                                },
                            ],
                        },
                        "time": {"created": 2.0},
                    },
                    {"type": "image", "mime": "image/png"},
                    {"type": "text", "text": "Final answer"},
                ],
            }
        ],
        "cursor": {"previous": None, "next": None},
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with caplog.at_level(logging.WARNING):
        async with make_client(handler) as client:
            messages = await client.get_messages("ses_1")

    assert isinstance(messages, SessionMessages)
    assistant = messages.data[0]
    assert isinstance(assistant, AssistantMessage)
    assert assistant.text == "Final answer"
    assert assistant.tool_parts[0].output_text == "3 passed"
    assert assistant.tool_parts[0].output_files[0].mime == "image/png"
    assert assistant.unsupported_content_types == ["image"]
    assert "unsupported assistant content block type" in caplog.text.lower()
    assert "image" in caplog.text


async def test_get_messages_malformed_content_provides_diagnostic_location() -> None:
    payload = {
        "data": [
            {
                "id": "msg_1",
                "time": {"created": 1.0},
                "type": "assistant",
                "agent": "build",
                "model": {"id": "model", "providerID": "provider"},
                "content": [{"type": "text"}],
            }
        ],
        "cursor": {"previous": None, "next": None},
    }

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with make_client(handler) as client:
        with pytest.raises(OpenCodeProtocolError) as exc_info:
            await client.get_messages("ses_1")
    message = str(exc_info.value)
    assert "Malformed session messages response" in message
    assert "text" in message
