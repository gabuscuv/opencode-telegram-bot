"""Tests for the mock-only scenario administration endpoint."""

from __future__ import annotations

from tests.helpers import (
    api_client,
    assert_error,
    create_session,
    fast_settings,
    get_session_info,
    prompt_session,
    wait_for_idle,
)


async def test_admin_endpoint_disabled_by_default() -> None:
    async with api_client(fast_settings()) as (client, _app):
        response = await client.post(
            "/_mock/scenario",
            json={"scenario": "failure"},
        )
        assert response.status_code == 404
        schema = (await client.get("/openapi.json")).json()
        assert "/_mock/scenario" not in schema["paths"]


async def test_admin_endpoint_can_be_enabled_by_settings_or_factory() -> None:
    async with api_client(fast_settings(enable_admin=True)) as (client, _app):
        response = await client.post("/_mock/scenario", json={"scenario": "failure"})
        assert response.status_code == 200
        assert response.json() == {
            "scenario": "failure",
            "session_id": None,
            "default_scenario": "failure",
            "session_scenarios": {},
        }

    async with api_client(fast_settings(enable_admin=False), enable_admin=True) as (
        client,
        _app,
    ):
        response = await client.post("/_mock/scenario", json={"scenario": "slow"})
        assert response.status_code == 200
        assert response.json()["default_scenario"] == "slow"


async def test_admin_sets_default_and_session_specific_scenarios() -> None:
    async with api_client(fast_settings(), enable_admin=True) as (client, _app):
        session_a = await create_session(client)
        session_b = await create_session(client)

        default_response = await client.post(
            "/_mock/scenario",
            json={"scenario": "failure"},
        )
        assert default_response.status_code == 200
        assert default_response.json()["default_scenario"] == "failure"

        override_response = await client.post(
            "/_mock/scenario",
            json={"scenario": "success", "session_id": session_b["id"]},
        )
        assert override_response.status_code == 200
        payload = override_response.json()
        assert payload["default_scenario"] == "failure"
        assert payload["scenario"] == "success"
        assert payload["session_id"] == session_b["id"]
        assert payload["session_scenarios"] == {session_b["id"]: "success"}

        await prompt_session(client, session_a["id"], "fails")
        a_messages = await wait_for_idle(client, session_a["id"])
        assert a_messages[-1]["outcome"] == "failed"
        assert (await get_session_info(client, session_a["id"]))["outcome"] == "failed"

        await prompt_session(client, session_b["id"], "succeeds")
        b_messages = await wait_for_idle(client, session_b["id"])
        assert b_messages[-1]["outcome"] == "succeeded"
        assert (await get_session_info(client, session_b["id"]))["outcome"] == "succeeded"


async def test_admin_validation_errors() -> None:
    async with api_client(fast_settings(), enable_admin=True) as (client, _app):
        assert_error(
            await client.post("/_mock/scenario", json={"scenario": "unknown"}),
            400,
            "InvalidRequestError",
        )
        assert_error(
            await client.post(
                "/_mock/scenario",
                json={"scenario": "success", "extra": True},
            ),
            400,
            "InvalidRequestError",
        )
        assert_error(
            await client.post(
                "/_mock/scenario",
                json={"scenario": "success", "session_id": "ses_missing"},
            ),
            404,
            "SessionNotFoundError",
            sessionID="ses_missing",
        )
        response = await client.post(
            "/_mock/scenario",
            content=b"{",
            headers={"content-type": "application/json"},
        )
        assert_error(response, 400, "InvalidRequestError")
