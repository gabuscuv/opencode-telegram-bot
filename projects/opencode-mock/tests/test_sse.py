"""Live-server SSE wire format and lifecycle event tests."""

from __future__ import annotations

import httpx

from opencode_mock.config import Scenario
from tests.helpers import (
    api_client,
    assert_error,
    collect_events_until,
    collect_until_idle,
    create_session,
    fast_settings,
    next_sse_event,
    prompt_session,
    running_mock,
)


async def test_sse_connected_and_success_lifecycle_wire_format() -> None:
    settings = fast_settings(success_delay=0.02)
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with client.stream("GET", "/api/event") as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.aiter_lines()

                connected = await next_sse_event(lines)
                assert connected["event"] == "server.connected"
                assert connected["data"]["type"] == "server.connected"
                assert connected["data"]["data"]["stream"].startswith("stream_")

                session = await create_session(client)
                item = await prompt_session(client, session["id"], "hello sse")
                events = await collect_until_idle(lines, timeout_s=4.0)

                assert [event["event"] for event in events] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                    "session.execution.succeeded",
                    "session.idle",
                ]
                created = events[0]["data"]["data"]
                assert created["sessionID"] == session["id"]
                assert created["version"] == "2.6.7"
                assert created["location"] == session["location"]
                assert events[1]["data"]["data"]["inboxID"] == item["id"]

                durable_events = [event for event in events if "durable" in event["data"]]
                assert [event["data"]["durable"]["seq"] for event in durable_events] == list(
                    range(len(durable_events))
                )
                for event in durable_events:
                    assert event["data"]["durable"]["version"] == 1
                    assert event["data"]["durable"]["aggregateID"] == session["id"]
                assert "durable" not in events[-1]["data"]

                all_ids = [connected["id"]] + [event["id"] for event in events]
                assert len(set(all_ids)) == len(all_ids)


async def test_sse_failure_lifecycle_includes_structured_error() -> None:
    settings = fast_settings(
        default_scenario=Scenario.FAILURE,
        failure_delay=0.01,
    )
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with client.stream("GET", "/api/event") as response:
                lines = response.aiter_lines()
                await next_sse_event(lines)

                session = await create_session(client)
                await prompt_session(client, session["id"], "fail")
                events = await collect_until_idle(lines, timeout_s=4.0)

                assert [event["event"] for event in events] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                    "session.execution.failed",
                    "session.idle",
                ]
                failed = events[-2]["data"]["data"]
                assert failed["error"] == {
                    "type": "mock_failure",
                    "message": "Mock execution failed",
                }


async def test_sse_types_filter_and_invalid_filter() -> None:
    async with api_client(fast_settings()) as (client, _app):
        assert_error(
            await client.get("/api/event", params={"types": "bogus"}),
            400,
            "InvalidRequestError",
            field="types",
        )
        assert_error(
            await client.get("/api/event", params={"types": ""}),
            400,
            "InvalidRequestError",
            field="types",
        )

    settings = fast_settings(success_delay=0.02)
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with client.stream(
                "GET",
                "/api/event",
                params={"types": "session.execution.succeeded,session.idle"},
            ) as response:
                lines = response.aiter_lines()
                connected = await next_sse_event(lines)
                assert connected["event"] == "server.connected"

                session = await create_session(client)
                await prompt_session(client, session["id"], "filtered")
                events = await collect_until_idle(lines, timeout_s=4.0)
                assert [event["event"] for event in events] == [
                    "session.execution.succeeded",
                    "session.idle",
                ]


async def test_sse_broadcasts_to_multiple_subscribers() -> None:
    settings = fast_settings(success_delay=0.02)
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with (
                client.stream("GET", "/api/event") as first,
                client.stream("GET", "/api/event") as second,
            ):
                assert first.status_code == 200
                assert second.status_code == 200
                first_lines = first.aiter_lines()
                second_lines = second.aiter_lines()

                first_connected = await next_sse_event(first_lines)
                second_connected = await next_sse_event(second_lines)
                assert first_connected["event"] == "server.connected"
                assert second_connected["event"] == "server.connected"

                session = await create_session(client)
                await prompt_session(client, session["id"], "broadcast")
                first_events = await collect_until_idle(first_lines, timeout_s=4.0)
                second_events = await collect_until_idle(second_lines, timeout_s=4.0)

                assert first_events == second_events
                assert [event["event"] for event in first_events] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                    "session.execution.succeeded",
                    "session.idle",
                ]
                assert all(
                    event["data"]["data"]["sessionID"] == session["id"]
                    for event in first_events
                    if "sessionID" in event["data"]["data"]
                )


async def test_sse_interrupt_events() -> None:
    settings = fast_settings(default_scenario=Scenario.NEVER_COMPLETE)
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with client.stream("GET", "/api/event") as response:
                lines = response.aiter_lines()
                await next_sse_event(lines)

                session = await create_session(client)
                await prompt_session(client, session["id"], "forever")
                before_interrupt = await collect_events_until(
                    lines,
                    lambda event: event["event"] == "session.execution.started",
                    timeout_s=4.0,
                )
                assert [event["event"] for event in before_interrupt] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                ]

                interrupt = await client.post(f"/api/session/{session['id']}/interrupt")
                assert interrupt.status_code == 200
                assert interrupt.json() == {"interrupted": True}

                after_interrupt = await collect_until_idle(lines, timeout_s=4.0)
                assert [event["event"] for event in after_interrupt] == [
                    "session.execution.interrupted",
                    "session.idle",
                ]
                interrupted = after_interrupt[0]["data"]["data"]
                assert interrupted == {
                    "sessionID": session["id"],
                    "reason": "user",
                }


async def test_sse_events_for_multiple_concurrent_sessions() -> None:
    settings = fast_settings(success_delay=0.03)
    async with running_mock(settings) as (_app, base_url):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(5.0),
        ) as client:
            async with client.stream("GET", "/api/event") as response:
                lines = response.aiter_lines()
                await next_sse_event(lines)

                first_session = await create_session(client, title="first")
                second_session = await create_session(client, title="second")
                await prompt_session(client, first_session["id"], "one")
                await prompt_session(client, second_session["id"], "two")

                idle_seen = 0

                def two_idle_events(event: dict) -> bool:
                    nonlocal idle_seen
                    if event["event"] == "session.idle":
                        idle_seen += 1
                    return idle_seen == 2

                events = await collect_events_until(
                    lines,
                    two_idle_events,
                    timeout_s=4.0,
                )

                by_session: dict[str, list[str]] = {
                    first_session["id"]: [],
                    second_session["id"]: [],
                }
                for event in events:
                    inner = event["data"]["data"]
                    session_id = inner.get("sessionID")
                    if session_id in by_session:
                        by_session[session_id].append(event["event"])

                assert by_session[first_session["id"]] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                    "session.execution.succeeded",
                    "session.idle",
                ]
                assert by_session[second_session["id"]] == [
                    "session.created",
                    "session.inbox.enqueued",
                    "session.inbox.delivered",
                    "session.execution.started",
                    "session.execution.succeeded",
                    "session.idle",
                ]
