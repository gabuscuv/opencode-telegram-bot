"""Command-line entry point for the Telegram supervisor."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from telegram_supervisor.config import Settings
from telegram_supervisor.diagnostics import install_log_redaction
from telegram_supervisor.persistence import TaskStore, TaskStoreError
from telegram_supervisor.supervisor import Supervisor
from telegram_supervisor.telegram_bot import run_bot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="telegram_supervisor",
        description=(
            "Telegram supervisor entry point. Normal invocation starts Telegram polling; "
            "use --check-config to validate configuration and exit."
        ),
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Load and validate environment configuration, then exit.",
    )
    return parser


def format_validation_error(error: ValidationError) -> str:
    """Format validation failures without echoing secret input values."""

    lines: list[str] = []
    for item in error.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in item["loc"])
        lines.append(f"- {location}: {item['msg']}")
    return "\n".join(lines)


def configure_logging(
    level_name: str | None = None,
    *,
    secrets: Sequence[str] = (),
) -> None:
    """Configure timestamped logs with pre-emission secret redaction.

    Routine HTTP client INFO logs (including Telegram getUpdates polling) are
    suppressed unless the Supervisor log level is DEBUG. Sanitized HTTP logs
    remain available at DEBUG for httpx/httpcore.
    """

    raw_level = (level_name or os.environ.get("SUPERVISOR_LOG_LEVEL", "INFO")).upper()
    level = getattr(logging, raw_level, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    install_log_redaction(secrets)
    http_level = logging.DEBUG if level <= logging.DEBUG else logging.WARNING
    logging.getLogger("httpx").setLevel(http_level)
    logging.getLogger("httpcore").setLevel(http_level)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = Settings()
    except ValidationError as error:
        print(
            "Invalid configuration:\n" + format_validation_error(error),
            file=sys.stderr,
        )
        return 2

    print(f"Configuration valid: {settings.safe_summary()}")
    if args.check_config:
        return 0

    secrets_to_redact = [settings.telegram_bot_token.get_secret_value()]
    secrets_to_redact.extend(
        project.password.get_secret_value()
        for project in settings.opencode_projects
        if project.password is not None
    )
    configure_logging(secrets=secrets_to_redact)
    store = TaskStore(settings.supervisor_database_path)
    supervisor = Supervisor(
        projects=settings.opencode_projects,
        store=store,
    )
    try:
        run_bot(settings, supervisor)
    finally:
        try:
            store.close()
        except TaskStoreError as exc:
            print(f"Failed to close task store: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
