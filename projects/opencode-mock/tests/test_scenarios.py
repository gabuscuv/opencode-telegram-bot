"""Execution scenario lifecycle tests."""

from __future__ import annotations

import asyncio
import time

import httpx

from opencode_mock.config import Scenario
from opencode_mock.main import create_app
from tests.helpers import (
    api_client,
    assert_error,
    create_session,
    fast_settings,
    get_messages,
    get_session_info,
    prompt_session,
    wait_for_idle,
)


async def test_success_scenario_messages_and_outcome() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        item = await prompt_session(client, session["id"], "build feature")

        messages = await wait_for_idle(client, session["id"])
        assert [message["type"] for message in messages] == [
            "user",
            "assistant",
            "idle",
        ]
        assert messages[0]["id"] == item["id"]
        assert messages[0]["text"] == "build feature"
        assert messages[1]["content"] == [{"type": "text", "text": "Mock reply: build feature"}]
        assert messages[1]["finish"] == "stop"
        assert messages[2]["outcome"] == "succeeded"
        assert "error" not in messages[2]

        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "succeeded"
        assert info["time"]["updated"] >= info["time"]["created"]


async def test_failure_scenario_messages_and_outcome() -> None:
    settings = fast_settings(default_scenario=Scenario.FAILURE)
    async with api_client(settings) as (client, _app):
        session = await create_session(client)
        await prompt_session(client, session["id"], "break")

        messages = await wait_for_idle(client, session["id"])
        assert [message["type"] for message in messages] == ["user", "idle"]
        assert messages[1]["outcome"] == "failed"
        assert messages[1]["error"] == {
            "type": "mock_failure",
            "message": "Mock execution failed",
        }
        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "failed"


async def test_slow_scenario_takes_longer_and_succeeds() -> None:
    slow_delay = 0.2
    settings = fast_settings(
        default_scenario=Scenario.SLOW,
        success_delay=0.01,
        slow_delay=slow_delay,
    )
    async with api_client(settings) as (client, _app):
        session = await create_session(client)
        started = time.monotonic()
        item = await prompt_session(client, session["id"], "slow task")
        prompt_elapsed = time.monotonic() - started
        assert prompt_elapsed < slow_delay / 2

        # Prompt acceptance is not completion: only the user message exists now.
        current = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in current] == ["user"]
        assert current[0]["id"] == item["id"]

        messages = await wait_for_idle(client, session["id"])
        elapsed = time.monotonic() - started
        assert elapsed >= slow_delay * 0.7
        assert [message["type"] for message in messages] == [
            "user",
            "assistant",
            "idle",
        ]
        assert messages[2]["outcome"] == "succeeded"
        assert messages[1]["content"][0]["text"] == "Mock reply: slow task"
        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "succeeded"


async def test_never_complete_stays_active_until_interrupted() -> None:
    settings = fast_settings(default_scenario=Scenario.NEVER_COMPLETE)
    async with api_client(settings) as (client, _app):
        session = await create_session(client)
        item = await prompt_session(client, session["id"], "forever")
        await asyncio.sleep(0.05)

        messages = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in messages] == ["user"]
        assert messages[0]["id"] == item["id"]
        info = await get_session_info(client, session["id"])
        assert "outcome" not in info

        response = await client.post(f"/api/session/{session['id']}/interrupt")
        assert response.status_code == 200
        assert response.json() == {"interrupted": True}

        messages = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in messages] == ["user", "idle"]
        assert messages[1]["outcome"] == "interrupted"
        assert "error" not in messages[1]
        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "interrupted"

        second = await client.post(f"/api/session/{session['id']}/interrupt")
        assert second.status_code == 200
        assert second.json() == {"interrupted": False}
        assert len((await get_messages(client, session["id"]))["data"]) == 2


async def test_interrupt_cancels_slow_execution_without_later_completion() -> None:
    settings = fast_settings(
        default_scenario=Scenario.SLOW,
        slow_delay=0.3,
    )
    async with api_client(settings) as (client, _app):
        session = await create_session(client)
        await prompt_session(client, session["id"], "cancel me")
        response = await client.post(f"/api/session/{session['id']}/interrupt")
        assert response.status_code == 200
        assert response.json() == {"interrupted": True}

        messages = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in messages] == ["user", "idle"]
        assert messages[1]["outcome"] == "interrupted"

        await asyncio.sleep(0.35)
        messages_after = (await get_messages(client, session["id"]))["data"]
        assert messages_after == messages
        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "interrupted"


async def test_prompt_after_idle_starts_new_execution() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client)
        await prompt_session(client, session["id"], "one")
        messages = await wait_for_idle(client, session["id"])
        assert messages[-1]["outcome"] == "succeeded"

        await prompt_session(client, session["id"], "two")
        messages = await wait_for_idle(client, session["id"], idle_count=2)
        assert [message["type"] for message in messages] == [
            "user",
            "assistant",
            "idle",
            "user",
            "assistant",
            "idle",
        ]
        assert messages[3]["text"] == "two"
        assert messages[4]["content"][0]["text"] == "Mock reply: two"
        assert messages[5]["outcome"] == "succeeded"
        info = await get_session_info(client, session["id"])
        assert info["outcome"] == "succeeded"


async def test_multiple_sessions_execute_independently_and_concurrently() -> None:
    settings = fast_settings(
        success_delay=0.02,
        slow_delay=0.25,
    )
    async with api_client(settings, enable_admin=True) as (client, _app):
        session_a = await create_session(client, title="A")
        session_b = await create_session(client, title="B")

        scenario_a = await client.post(
            "/_mock/scenario",
            json={"scenario": "slow", "session_id": session_a["id"]},
        )
        assert scenario_a.status_code == 200
        scenario_b = await client.post(
            "/_mock/scenario",
            json={"scenario": "success", "session_id": session_b["id"]},
        )
        assert scenario_b.status_code == 200

        await prompt_session(client, session_a["id"], "slow A")
        await prompt_session(client, session_b["id"], "fast B")

        b_messages = await wait_for_idle(client, session_b["id"], timeout_s=1.0)
        assert b_messages[2]["outcome"] == "succeeded"
        a_in_progress = (await get_messages(client, session_a["id"]))["data"]
        assert [message["type"] for message in a_in_progress] == ["user"]

        a_messages = await wait_for_idle(client, session_a["id"])
        assert a_messages[2]["outcome"] == "succeeded"
        assert a_messages[1]["content"][0]["text"] == "Mock reply: slow A"
        assert b_messages[1]["content"][0]["text"] == "Mock reply: fast B"
        assert (await get_session_info(client, session_a["id"]))["outcome"] == "succeeded"
        assert (await get_session_info(client, session_b["id"]))["outcome"] == "succeeded"


async def test_shutdown_cancels_active_executions() -> None:
    settings = fast_settings(default_scenario=Scenario.NEVER_COMPLETE)
    app = create_app(settings)
    task = None
    session_id = ""

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://mock.test") as client:
            session = await create_session(client)
            session_id = session["id"]
            await prompt_session(client, session_id, "forever")
            mock_session = app.state.mock.sessions[session_id]
            assert mock_session.execution is not None
            task = mock_session.execution.task
            assert not task.done()

    assert task is not None
    assert task.done()
    assert task.cancelled()
    assert app.state.mock.sessions[session_id].execution is None


async def test_busy_session_conflict_reported_per_request() -> None:
    settings = fast_settings(success_delay=0.2)
    async with api_client(settings) as (client, _app):
        session = await create_session(client)
        await prompt_session(client, session["id"], "first")
        conflict = await client.post(
            f"/api/session/{session['id']}/prompt",
            json={"text": "second"},
        )
        assert_error(conflict, 409, "ConflictError", resource=session["id"])
        await wait_for_idle(client, session["id"])
