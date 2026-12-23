"""Contract and validation tests for the mock HTTP endpoints."""

from __future__ import annotations

import pytest

from opencode_mock.config import Scenario, Settings
from tests.helpers import (
    SESSION_ID_RE,
    api_client,
    assert_error,
    create_session,
    fast_settings,
    get_messages,
    get_session_info,
    prompt_session,
    wait_for_idle,
)


async def test_server_info_contract() -> None:
    async with api_client(fast_settings()) as (client, _app):
        response = await client.get("/api/info")
        assert response.status_code == 200
        data = response.json()
        allowed = {"version", "pid", "hostname", "urls", "paths", "capabilities"}
        assert {"version", "pid", "urls", "paths"} <= set(data) <= allowed
        assert data["version"] == "2.6.7"
        assert isinstance(data["pid"], int) and data["pid"] >= 0
        assert isinstance(data["urls"], list) and data["urls"]
        assert all(isinstance(url, str) for url in data["urls"])
        assert set(data["paths"]) == {"tmp"}
        assert isinstance(data["paths"]["tmp"], str)
        assert "data" not in data


async def test_session_create_get_and_idempotency() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        assert SESSION_ID_RE.match(session["id"])
        assert session["cost"] == 0
        assert session["tokens"] == {
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        }
        assert "outcome" not in session
        fetched = await get_session_info(client, session["id"])
        assert fetched == session

        explicit = await create_session(
            client,
            id="ses_custom",
            title="Custom",
            metadata={"key": "value"},
            location={"directory": "/tmp/project"},
            agent="build",
            model={"id": "model-x", "providerID": "provider-y", "variant": "fast"},
            permissions=[{"action": "read", "resource": "*", "effect": "allow"}],
        )
        assert explicit["id"] == "ses_custom"
        assert explicit["title"] == "Custom"
        assert explicit["metadata"] == {"key": "value"}
        assert explicit["location"] == {"directory": "/tmp/project"}
        assert explicit["agent"] == "build"
        assert explicit["model"] == {
            "id": "model-x",
            "providerID": "provider-y",
            "variant": "fast",
        }
        assert explicit["permissions"] == [{"action": "read", "resource": "*", "effect": "allow"}]

        again = await create_session(client, id="ses_custom", title="Changed")
        assert again == explicit
        existing = await create_session(client, id=session["id"], title="Nope")
        assert existing == session
        assert (await get_session_info(client, "ses_custom")) == explicit


async def test_child_session_inherits_parent_properties() -> None:
    async with api_client(fast_settings()) as (client, _app):
        parent = await create_session(
            client,
            title="Parent",
            metadata={"a": 1},
            location={"directory": "/tmp/parent"},
            agent="plan",
            model={"id": "m", "providerID": "p"},
        )
        child = await create_session(client, parentID=parent["id"])
        assert child["parentID"] == parent["id"]
        assert child["location"] == parent["location"]
        assert child["metadata"] == parent["metadata"]
        assert child["agent"] == parent["agent"]
        assert child["model"] == parent["model"]

        child2 = await create_session(
            client,
            parentID=parent["id"],
            metadata={"b": 2},
            location={"directory": "/tmp/ignored"},
        )
        assert child2["location"] == parent["location"]
        assert child2["metadata"] == {"b": 2}
        assert child2["parentID"] == parent["id"]


async def test_session_errors_and_validation() -> None:
    async with api_client(fast_settings()) as (client, _app):
        assert_error(
            await client.get("/api/session/bad"),
            400,
            "InvalidRequestError",
            field="sessionID",
        )
        assert_error(
            await client.get("/api/session/ses_missing"),
            404,
            "SessionNotFoundError",
            sessionID="ses_missing",
        )

        invalid_bodies = [
            {"id": "bad"},
            {"id": "msg_1"},
            {"bogus": 1},
            {"location": {}},
            {"model": {"id": "m"}},
            {"permissions": [{"action": "a", "resource": "r", "effect": "maybe"}]},
        ]
        for payload in invalid_bodies:
            response = await client.post("/api/session", json=payload)
            assert_error(response, 400, "InvalidRequestError")

        malformed = await client.post(
            "/api/session",
            content=b"{",
            headers={"content-type": "application/json"},
        )
        assert_error(malformed, 400, "InvalidRequestError")
        assert_error(
            await client.post("/api/session"),
            400,
            "InvalidRequestError",
        )
        assert_error(
            await client.post("/api/session", json=[]),
            400,
            "InvalidRequestError",
        )
        assert_error(
            await client.post("/api/session", json={"parentID": "bad"}),
            400,
            "InvalidRequestError",
        )
        assert_error(
            await client.post("/api/session", json={"parentID": "ses_nope"}),
            404,
            "SessionNotFoundError",
            sessionID="ses_nope",
        )


async def test_unknown_and_invalid_session_on_message_prompt_interrupt() -> None:
    async with api_client(fast_settings()) as (client, _app):
        invalid_calls = [
            ("get", "/api/session/bad/message", {}),
            ("post", "/api/session/bad/prompt", {"json": {"text": "hi"}}),
            ("post", "/api/session/bad/interrupt", {}),
        ]
        for method, path, kwargs in invalid_calls:
            response = await getattr(client, method)(path, **kwargs)
            assert_error(response, 400, "InvalidRequestError", field="sessionID")

        missing_calls = [
            ("get", "/api/session/ses_missing/message", {}),
            ("post", "/api/session/ses_missing/prompt", {"json": {"text": "hi"}}),
            ("post", "/api/session/ses_missing/interrupt", {}),
        ]
        for method, path, kwargs in missing_calls:
            response = await getattr(client, method)(path, **kwargs)
            assert_error(response, 404, "SessionNotFoundError", sessionID="ses_missing")


async def test_messages_filters_and_validation() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        await prompt_session(client, session["id"], "hello")
        await wait_for_idle(client, session["id"])

        all_messages = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in all_messages] == [
            "user",
            "assistant",
            "idle",
        ]

        assistant_only = (await get_messages(client, session["id"], type="assistant"))["data"]
        assert len(assistant_only) == 1
        assert assistant_only[0]["type"] == "assistant"
        assert "hello" in assistant_only[0]["content"][0]["text"]

        reversed_messages = (await get_messages(client, session["id"], order="desc"))["data"]
        assert [message["type"] for message in reversed_messages] == [
            "idle",
            "assistant",
            "user",
        ]
        limited = (await get_messages(client, session["id"], limit="1"))["data"]
        assert [message["type"] for message in limited] == ["user"]

        assert_error(
            await client.get(
                f"/api/session/{session['id']}/message",
                params={"type": "bogus"},
            ),
            400,
            "InvalidRequestError",
            field="type",
        )
        assert_error(
            await client.get(
                f"/api/session/{session['id']}/message",
                params={"order": "sideways"},
            ),
            400,
            "InvalidRequestError",
            field="order",
        )
        assert_error(
            await client.get(
                f"/api/session/{session['id']}/message",
                params={"cursor": "abc"},
            ),
            400,
            "InvalidCursorError",
        )
        assert_error(
            await client.get(
                f"/api/session/{session['id']}/message",
                params={"limit": "x"},
            ),
            400,
            "InvalidRequestError",
            field="limit",
        )
        assert_error(
            await client.get(
                f"/api/session/{session['id']}/message",
                params={"limit": "-1"},
            ),
            400,
            "InvalidRequestError",
            field="limit",
        )


async def test_prompt_validation_idempotency_and_conflicts() -> None:
    async with api_client(fast_settings(success_delay=0.2)) as (client, _app):
        session = await create_session(client)
        bad_bodies = [
            {},
            {"text": 1},
            {"text": "hi", "extra": True},
            {"text": "hi", "id": "bad"},
            {"text": "hi", "delivery": "now"},
            {"text": "hi", "resume": "false"},
            {"text": "hi", "files": [{}]},
            {"text": "hi", "agents": [{}]},
            {"text": "hi", "skills": [{}]},
            {"text": "hi", "metadata": []},
        ]
        for payload in bad_bodies:
            response = await client.post(
                f"/api/session/{session['id']}/prompt",
                json=payload,
            )
            assert_error(response, 400, "InvalidRequestError")

        item = await prompt_session(
            client,
            session["id"],
            "first",
            id="msg_custom",
            metadata={"trace": "t1"},
        )
        assert item["id"] == "msg_custom"
        assert item["payload"] == {"text": "first", "metadata": {"trace": "t1"}}

        retry = await prompt_session(client, session["id"], "changed", id="msg_custom")
        assert retry == item

        busy = await client.post(
            f"/api/session/{session['id']}/prompt",
            json={"text": "busy"},
        )
        assert_error(busy, 409, "ConflictError", resource=session["id"])

        messages = await wait_for_idle(client, session["id"])
        assert [message["type"] for message in messages] == [
            "user",
            "assistant",
            "idle",
        ]
        assert messages[0]["text"] == "first"
        assert messages[0]["metadata"] == {"trace": "t1"}

        retry_after = await prompt_session(client, session["id"], "ignored", id="msg_custom")
        assert retry_after == item
        assert len((await get_messages(client, session["id"]))["data"]) == 3

        other = await create_session(client)
        conflict = await client.post(
            f"/api/session/{other['id']}/prompt",
            json={"text": "conflict", "id": "msg_custom"},
        )
        assert_error(conflict, 409, "ConflictError", resource=session["id"])

        assistant_id = messages[1]["id"]
        assert_error(
            await client.post(
                f"/api/session/{other['id']}/prompt",
                json={"text": "reuse", "id": assistant_id},
            ),
            409,
            "ConflictError",
        )

        await prompt_session(client, other["id"], "second", metadata={"source": "test"})
        other_messages = await wait_for_idle(client, other["id"])
        assert [message["type"] for message in other_messages] == [
            "user",
            "assistant",
            "idle",
        ]
        assert other_messages[0]["metadata"] == {"source": "test"}
        assert "second" in other_messages[1]["content"][0]["text"]


async def test_prompt_resume_false_stays_in_inbox() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        item = await prompt_session(
            client,
            session["id"],
            "queued",
            resume=False,
            delivery="queue",
        )
        assert item["delivery"] == "queue"
        assert (await get_messages(client, session["id"]))["data"] == []
        info = await get_session_info(client, session["id"])
        assert "outcome" not in info

        response = await client.post(f"/api/session/{session['id']}/interrupt")
        assert response.status_code == 200
        assert response.json() == {"interrupted": False}

        await prompt_session(client, session["id"], "next")
        messages = await wait_for_idle(client, session["id"])
        assert [message["type"] for message in messages] == [
            "user",
            "assistant",
            "idle",
        ]
        assert messages[0]["text"] == "next"


async def test_interrupt_idle_and_validation() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        response = await client.post(f"/api/session/{session['id']}/interrupt")
        assert response.status_code == 200
        assert response.json() == {"interrupted": False}

        assert_error(
            await client.post(
                f"/api/session/{session['id']}/interrupt",
                params={"resume": "maybe"},
            ),
            400,
            "InvalidRequestError",
            field="resume",
        )
        assert_error(
            await client.post("/api/session/ses_missing/interrupt"),
            404,
            "SessionNotFoundError",
            sessionID="ses_missing",
        )


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "OPENCODE_MOCK_SUCCESS_DELAY",
        "OPENCODE_MOCK_FAILURE_DELAY",
        "OPENCODE_MOCK_SLOW_DELAY",
        "OPENCODE_MOCK_ENABLE_ADMIN",
        "OPENCODE_MOCK_DEFAULT_SCENARIO",
        "OPENCODE_MOCK_VERSION",
        "OPENCODE_MOCK_TMP_PATH",
        "OPENCODE_MOCK_DEFAULT_DIRECTORY",
    ):
        monkeypatch.delenv(name, raising=False)

    defaults = Settings.from_env()
    assert defaults.enable_admin is False
    assert defaults.default_scenario is Scenario.SUCCESS
    assert defaults.version == "2.6.7"

    monkeypatch.setenv("OPENCODE_MOCK_SUCCESS_DELAY", "0.01")
    monkeypatch.setenv("OPENCODE_MOCK_FAILURE_DELAY", "0.02")
    monkeypatch.setenv("OPENCODE_MOCK_SLOW_DELAY", "0.5")
    monkeypatch.setenv("OPENCODE_MOCK_ENABLE_ADMIN", "true")
    monkeypatch.setenv("OPENCODE_MOCK_DEFAULT_SCENARIO", "slow")
    monkeypatch.setenv("OPENCODE_MOCK_TMP_PATH", "/tmp/mock-tmp")
    monkeypatch.setenv("OPENCODE_MOCK_DEFAULT_DIRECTORY", "/tmp/mock-dir")
    settings = Settings.from_env()
    assert settings.success_delay == 0.01
    assert settings.failure_delay == 0.02
    assert settings.slow_delay == 0.5
    assert settings.enable_admin is True
    assert settings.default_scenario is Scenario.SLOW
    assert settings.tmp_path == "/tmp/mock-tmp"
    assert settings.default_directory == "/tmp/mock-dir"

    monkeypatch.setenv("OPENCODE_MOCK_SLOW_DELAY", "not-a-number")
    with pytest.raises(ValueError):
        Settings.from_env()

    monkeypatch.setenv("OPENCODE_MOCK_SLOW_DELAY", "0.5")
    monkeypatch.setenv("OPENCODE_MOCK_ENABLE_ADMIN", "maybe")
    with pytest.raises(ValueError):
        Settings.from_env()

    monkeypatch.setenv("OPENCODE_MOCK_ENABLE_ADMIN", "false")
    monkeypatch.setenv("OPENCODE_MOCK_DEFAULT_SCENARIO", "invalid")
    with pytest.raises(ValueError):
        Settings.from_env()

    with pytest.raises(ValueError):
        Settings(success_delay=-1)
    with pytest.raises(ValueError):
        Settings(slow_delay=-1)


async def test_error_responses_are_json_contract_shapes() -> None:
    async with api_client(fast_settings()) as (client, _app):
        response = await client.get("/api/session/ses_missing")
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert set(response.json()) == {"_tag", "sessionID", "message"}

        validation = await client.post("/api/session", json={"id": "bad"})
        assert_error(validation, 400, "InvalidRequestError", field="id")
        assert isinstance(validation.json()["message"], str)
