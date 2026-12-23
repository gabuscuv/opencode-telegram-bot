from __future__ import annotations

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_client import HttpOpenCodeClient, OpenCodeClient

EXPECTED_METHODS = {
    "get_server_info",
    "create_session",
    "get_session",
    "send_prompt",
    "get_messages",
    "interrupt",
    "subscribe_events",
}


def test_interface_declares_required_domain_operations() -> None:
    for method_name in EXPECTED_METHODS:
        assert hasattr(OpenCodeClient, method_name)


async def test_http_client_satisfies_protocol_and_closes_cleanly() -> None:
    project = ProjectConfig(id="mock", base_url="http://opencode.test")

    client = HttpOpenCodeClient(project)
    assert isinstance(client, OpenCodeClient)
    await client.aclose()

    async with HttpOpenCodeClient(project) as managed:
        assert isinstance(managed, OpenCodeClient)
