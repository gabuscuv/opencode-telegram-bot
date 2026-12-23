from __future__ import annotations

import asyncio

from tests.helpers import (
    api_client,
    assert_error,
    create_session,
    fast_settings,
    get_messages,
    prompt_session,
    wait_for_idle,
)


async def test_list_sessions_filters_order_limit_and_search() -> None:
    async with api_client(fast_settings()) as (client, _app):
        first = await create_session(
            client,
            title="Configure Blender MCP",
            location={"directory": "/workspace/blender"},
        )
        await asyncio.sleep(0.002)
        second = await create_session(
            client,
            title="Blender scene generation",
            location={"directory": "/workspace/blender"},
        )
        await asyncio.sleep(0.002)
        child = await create_session(client, parentID=first["id"])
        await asyncio.sleep(0.002)
        third = await create_session(
            client,
            title=".NET migration",
            location={"directory": "/workspace/dotnet"},
        )

        response = await client.get("/api/session")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"data", "cursor"}
        assert body["cursor"] == {"previous": None, "next": None}
        assert [item["id"] for item in body["data"]] == [
            third["id"],
            child["id"],
            second["id"],
            first["id"],
        ]

        asc = await client.get("/api/session", params={"order": "asc", "limit": "2"})
        assert [item["id"] for item in asc.json()["data"]] == [first["id"], second["id"]]

        search = await client.get(
            "/api/session",
            params={"search": "blender", "order": "asc"},
        )
        assert [item["id"] for item in search.json()["data"]] == [first["id"], second["id"]]

        wildcard = await client.get("/api/session", params={"search": "Blender%scene"})
        assert [item["id"] for item in wildcard.json()["data"]] == [second["id"]]

        roots = await client.get("/api/session", params={"parentID": "null"})
        assert child["id"] not in [item["id"] for item in roots.json()["data"]]

        children = await client.get("/api/session", params={"parentID": first["id"]})
        assert [item["id"] for item in children.json()["data"]] == [child["id"]]

        directory = await client.get(
            "/api/session",
            params={"directory": "/workspace/dotnet"},
        )
        assert [item["id"] for item in directory.json()["data"]] == [third["id"]]

        archived = await client.get("/api/session", params={"archived": "true"})
        assert archived.json()["data"] == []


async def test_list_sessions_validation_and_empty_result() -> None:
    async with api_client(fast_settings()) as (client, _app):
        empty = await client.get("/api/session")
        assert empty.status_code == 200
        assert empty.json() == {
            "data": [],
            "cursor": {"previous": None, "next": None},
        }

        assert_error(
            await client.get("/api/session", params={"order": "sideways"}),
            400,
            "InvalidRequestError",
            field="order",
        )
        assert_error(
            await client.get("/api/session", params={"limit": "many"}),
            400,
            "InvalidRequestError",
            field="limit",
        )
        assert_error(
            await client.get("/api/session", params={"limit": "-1"}),
            400,
            "InvalidRequestError",
            field="limit",
        )
        assert_error(
            await client.get("/api/session", params={"parentID": "bad"}),
            400,
            "InvalidRequestError",
            field="parentID",
        )
        assert_error(
            await client.get("/api/session", params={"archived": "maybe"}),
            400,
            "InvalidRequestError",
            field="archived",
        )
        assert_error(
            await client.get("/api/session", params={"cursor": "next"}),
            400,
            "InvalidCursorError",
        )


async def test_active_sessions_reports_only_running_executions() -> None:
    async with api_client(fast_settings(slow_delay=1.0)) as (client, _app):
        initial = await client.get("/api/session/active")
        assert initial.status_code == 200
        assert initial.json() == {"data": {}}

        completed_session = await create_session(client, title="Completed")
        await prompt_session(client, completed_session["id"], "quick")
        await wait_for_idle(client, completed_session["id"])
        after_complete = await client.get("/api/session/active")
        assert after_complete.json() == {"data": {}}

        slow_session = await create_session(client, title="Slow")
        await prompt_session(client, slow_session["id"], "slow work")
        active = await client.get("/api/session/active")
        assert active.status_code == 200
        assert active.json() == {"data": {slow_session["id"]: {"type": "running"}}}

        interrupted = await client.post(f"/api/session/{slow_session['id']}/interrupt")
        assert interrupted.status_code == 200
        assert interrupted.json() == {"interrupted": True}
        after_interrupt = await client.get("/api/session/active")
        assert after_interrupt.json() == {"data": {}}


async def test_externally_populated_messages_can_be_limited_and_ordered() -> None:
    async with api_client(fast_settings()) as (client, _app):
        session = await create_session(client, title="History")
        await prompt_session(client, session["id"], "hello")
        await wait_for_idle(client, session["id"])

        all_messages = (await get_messages(client, session["id"]))["data"]
        assert [message["type"] for message in all_messages] == [
            "user",
            "assistant",
            "idle",
        ]

        latest_two = (await get_messages(client, session["id"], limit="2", order="desc"))["data"]
        # Mock returns descending order; supervisor reverses for display.
        assert latest_two == list(reversed(all_messages))[:2]

        assistants = (await get_messages(client, session["id"], type="assistant"))["data"]
        assert [message["type"] for message in assistants] == ["assistant"]
