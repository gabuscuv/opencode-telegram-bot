# Development

The repository contains two independent Python 3.12+ projects managed with `uv`:

- `projects/opencode-mock` — deterministic OpenCode 2.6.7 HTTP API mock.
- `projects/telegram-bot` — Telegram interface and OpenCode supervisor.

Each project has its own `pyproject.toml`, `uv.lock`, virtual environment, and tests. They can be installed, tested, and run independently.

## Prerequisites

- Python 3.12+
- `uv` (https://docs.astral.sh/uv/)
- Git

No Docker socket access, real OpenCode instances, or real LLM providers are required for the automated test suites.

## OpenCode API Mock

```bash
cd projects/opencode-mock
uv sync
uv run pytest
uv run ruff check .
uv run ruff format --check .

# Start locally (admin scenario endpoint disabled by default)
uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096
```

Mock-only scenario control is disabled by default. For local development/testing:

```bash
OPENCODE_MOCK_ENABLE_ADMIN=true \
OPENCODE_MOCK_SLOW_DELAY=0.3 \
uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096
```

Then set scenarios with `POST /_mock/scenario` (`success`, `failure`, `slow`, `never_complete`). Do not expose this endpoint outside development and testing. See `projects/opencode-mock/README.md` for settings and the implemented endpoint subset.

## Telegram Supervisor

```bash
cd projects/telegram-bot
uv sync
uv run pytest
uv run ruff check .
uv run ruff format --check .

# Validate configuration without polling Telegram or contacting OpenCode
uv run python -m telegram_supervisor.main --check-config

# Run the Telegram bot / supervisor (requires valid Telegram and project configuration)
uv run python -m telegram_supervisor.main
```

Configuration is supplied through environment variables; `.env.example` is a template and is not loaded automatically. Required variables are `TELEGRAM_BOT_TOKEN`, `TELEGRAM_AUTHORIZED_USER_IDS`, and `OPENCODE_PROJECTS`. `SUPERVISOR_DATABASE_PATH` optionally sets the SQLite file path (default `supervisor.db`). `SUPERVISOR_PROACTIVE_SESSION_NOTIFICATIONS` controls proactive external/TUI session notifications (default `true`). Never commit credentials.

Proactive session notifications use the independent `SessionEventMonitor` in `session_monitor.py`, which subscribes to the unfiltered `GET /api/event` stream per configured OpenCode instance (no query parameters), suppresses supervisor-managed sessions and historical startup baseline sessions, filters relevant event types and validates their payload schemas locally, and persists dedup keys in `processed_notifications`. Origin is reported as `External / origin unknown` unless OpenCode evidence/task association identifies it as supervisor-managed. Notifications include `Inspect session` / `Recent history` inline buttons handled by `CallbackQueryHandler`; completion notifications are metadata/outcome only by default, with optional final-assistant summary via `SUPERVISOR_NOTIFICATION_INCLUDE_SUMMARY` / `SUPERVISOR_NOTIFICATION_SUMMARY_MAX_CHARS` (reasoning, tool output, and fenced code blocks excluded).

Telegram commands: `/start`, `/help`, `/projects`, `/task <project> <prompt>`, `/status [task_id]`, `/cancel <task_id>`, `/sessions <project> [limit]`, `/session <project> <session_id|number>`, `/history <project> <session_id|number> [limit]`. Every command enforces the authorized-user allowlist before taking action. Responses use centralized Telegram HTML rendering/validation, escape all dynamic content, and split long messages into independently valid chunks; `/sessions` numbers are scoped to the authorized user and project for the current process.

Logs are timestamped and contextual (`project`, `task`, `session`, operation/stage, sanitized error details). `SUPERVISOR_LOG_LEVEL` defaults to `INFO`; set `DEBUG` for detailed request/parsing lifecycle logs. The global Telegram error handler logs unexpected exceptions with tracebacks and sends a safe fallback reply without stopping polling. A pre-emission redaction filter covers `httpx`/`httpcore`/`telegram` and root handlers so bot tokens in API URLs, authorization headers, query secrets, and tracebacks are never emitted; routine HTTP INFO polling is suppressed at default `INFO`.

Session activity uses `GET /api/session/active` as the authoritative current-execution source, with `Session.Info.outcome` treated only as an optional last recorded terminal outcome. If active state cannot be retrieved, sessions display `UNKNOWN`; this external/TUI activity behavior is verified against the mock only until tested against a real OpenCode 2.6.7 instance. A Telegram bot token previously exposed in HTTP logs must be rotated via BotFather.

## Live Mock Integration Tests

The supervisor's live mock integration tests are skipped during normal independent test runs. To run them, start the mock with admin enabled and a nonzero slow delay so cross-project concurrency is observable, then point the supervisor tests at it:

```bash
# Terminal 1
cd projects/opencode-mock
OPENCODE_MOCK_ENABLE_ADMIN=true OPENCODE_MOCK_SLOW_DELAY=0.3 \
  uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096

# Terminal 2
cd projects/telegram-bot
OPENCODE_MOCK_BASE_URL=http://127.0.0.1:4096 \
  uv run pytest tests/test_mock_integration.py -q
```

The integration tests cover the HTTP/SSE client contract and supervisor end-to-end flows: server info, session list/filtering, sessions/messages, success, failure, slow, non-completing/interrupted execution, per-project serialization, cross-project concurrency, messages/result retrieval, and recovery reconciliation. Stop the mock after the run.

## Current Validation Scope

- Both projects build and install independently; tests and Ruff checks pass without network access or real OpenCode/Telegram credentials.
- The mock is validated against `contracts/opencode/2.6.7/openapi.json` and its own automated tests.
- The supervisor is validated against unit/fake OpenCode clients and the accepted local mock.
- Validation against existing real OpenCode instances and a real Telegram bot token remains pending.
