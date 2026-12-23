from __future__ import annotations

from telegram.ext import CommandHandler

from telegram_supervisor.commands import COMMANDS
from telegram_supervisor.config import ProjectConfig, Settings
from telegram_supervisor.persistence import TaskStore
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_bot import build_application
from tests.support import FakeOpenCodeClient


def test_build_application_registers_commands_without_network() -> None:
    project = ProjectConfig(
        id="blender",
        base_url="http://opencode.test",
    )
    settings = Settings(
        telegram_bot_token="123456:TEST-token",
        telegram_authorized_user_ids=[101],
        opencode_projects=[project],
    )
    store = TaskStore(":memory:")
    supervisor = Supervisor(
        [project],
        store,
        client_factory=lambda _project: FakeOpenCodeClient(),
        reconnect_delay=0.01,
    )

    application = build_application(settings, supervisor)

    handlers = application.handlers[0]
    registered = {
        command
        for handler in handlers
        if isinstance(handler, CommandHandler)
        for command in handler.commands
    }
    assert registered == set(COMMANDS)
    store.close()
