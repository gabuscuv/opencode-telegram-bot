# Telegram Agent Status

## Ownership

`projects/telegram-bot/**`

## Current State

Phase D complete: SQLite task persistence, async supervisor core (queues, dispatch, monitoring, interruption/cancellation, restart recovery), Telegram command handling/wiring, and polling entry point implemented and verified against unit/fake-client tests and the live accepted mock. Awaiting main-agent review and final real-environment validation.

## Current Task

Done: Phase D supervisor functionality and Telegram command handling.

## Completed Work

### Phase D — Supervisor runtime and Telegram commands

- **Persistence (`persistence.py`, `config.py`, `models.py`)**
  - Added `SUPERVISOR_DATABASE_PATH` setting (default `supervisor.db`, alias property `database_path`).
  - Added stdlib `sqlite3` `TaskStore` supporting `initialize`, `upsert`, `get`, `list_tasks(status/project filters)`, `list_non_terminal`, and `close`.
  - Persists all task fields including `session_id`, `outcome`, `error`, and new `result`, storing UTC-aware timestamps and returning explicit `TaskStoreError` failures.
  - Added `Task.result` and `Task.attach_session`.
- **Supervisor core (`supervisor.py`)**
  - `Supervisor(projects | Settings, store, *, client_factory=None, on_task_change=None, reconnect_delay=0.5)` with async context manager/`start`/`shutdown`.
  - Public API: `submit_task`, sync `get_task`/`list_tasks`/`list_projects`, `cancel_task`, `request_interrupt`, `wait_for_task`, `set_task_change_callback`.
  - Per-project FIFO queues with one active execution slot each; independent project worker tasks allow cross-project concurrency while serializing within a project.
  - Dispatch creates a session, persists `session_id`, subscribes to `/api/event` and waits for initial stream readiness before `send_prompt`; acceptance is not treated as completion.
  - Handles started/succeeded/failed/interrupted/idle events, assistant result retrieval, structured error text, callback notifications, and password redaction.
  - Reconciliation via `get_session`/`get_messages` on stream end, disconnect, or `session.idle`; communication failures retry with configurable delay while keeping the task active and slot held.
  - Interruption/cancellation semantics: queued task cancellation removes from queue and marks `CANCELLED`; running interrupt transitions to `INTERRUPTING`, reverts to `RUNNING` with `InterruptRequestError` on client rejection/error, and finalizes `INTERRUPTED` via monitor/reconciliation; `DISPATCHING` cancellation and terminal interruption are rejected with clear `TaskStateError`.
  - Restart recovery: requeues persisted `QUEUED` tasks FIFO, fails unconfirmed `DISPATCHING` tasks as "outcome unknown after restart" without redispatching, reconciles terminal outcomes for active session-backed tasks, reattaches active `RUNNING` monitoring, and attempts interrupt/reconcile for active `INTERRUPTING`; unreachable servers are retried in background without releasing/redispatching.
  - Shutdown cancels workers, closes streams/clients, preserves active persisted task state, and leaves no worker tasks.
- **Telegram commands and entry point (`commands.py`, `telegram_bot.py`, `main.py`)**
  - Added independent `parse_command`, `CommandService`, status/notification formatters for `/help`, `/projects`, `/task <project> <prompt>`, `/status <task_id>`, `/cancel <task_id>`.
  - Every command enforces `TelegramAuthorization` first; unauthorized/missing users are denied with no supervisor action.
  - Added thin PTB wiring with `build_application`/`run_bot`, command handlers, unknown-command fallback, lifecycle `post_init` (start supervisor + notification callback) and `post_shutdown` (shutdown supervisor); notifications use requester Telegram user ID as private chat ID.
  - `main.py` keeps safe `--help` and `--check-config`; normal invocation creates store/supervisor, runs polling, and closes store on exit; importing modules requires no credentials and has no side effects.
- **Tests**
  - Added `test_persistence.py`, `test_supervisor.py`, `test_commands.py`, `test_telegram_bot.py`; updated `test_main.py` to monkeypatch `run_bot` and never touch Telegram network.
  - Added shared deterministic fake in `tests/support.py`.
  - Extended gated `tests/test_mock_integration.py` with live-mock supervisor success, failure, never-complete interrupt, cross-project concurrency/within-project serialization, and recovery reconciliation tests.
  - Updated `.env.example`, `.gitignore`, and project README.

### Earlier Phases — Foundation and OpenCode client

- Foundation: `uv`/Python 3.12 project, src layout, pydantic-settings config with secret masking, task/project models/lifecycle validation, Telegram allowlist authorization, initial entry point (89 tests).
- Phase C: HTTPX OpenCode 2.6.7 client (`HttpOpenCodeClient`) with typed models/errors, Basic Auth, timeouts, SSE parsing/filtering/cleanup/cancellation, and 6 live-mock client integration tests (120 passed + 6 skipped at that milestone).

## Files Changed

- `projects/telegram-bot/pyproject.toml`
- `projects/telegram-bot/uv.lock`
- `projects/telegram-bot/.gitignore`
- `projects/telegram-bot/.env.example`
- `projects/telegram-bot/README.md`
- `projects/telegram-bot/src/telegram_supervisor/__init__.py`
- `projects/telegram-bot/src/telegram_supervisor/auth.py`
- `projects/telegram-bot/src/telegram_supervisor/commands.py`
- `projects/telegram-bot/src/telegram_supervisor/config.py`
- `projects/telegram-bot/src/telegram_supervisor/main.py`
- `projects/telegram-bot/src/telegram_supervisor/models.py`
- `projects/telegram-bot/src/telegram_supervisor/opencode_client.py`
- `projects/telegram-bot/src/telegram_supervisor/opencode_errors.py`
- `projects/telegram-bot/src/telegram_supervisor/opencode_models.py`
- `projects/telegram-bot/src/telegram_supervisor/persistence.py`
- `projects/telegram-bot/src/telegram_supervisor/supervisor.py`
- `projects/telegram-bot/src/telegram_supervisor/telegram_bot.py`
- `projects/telegram-bot/tests/__init__.py`
- `projects/telegram-bot/tests/conftest.py`
- `projects/telegram-bot/tests/support.py`
- `projects/telegram-bot/tests/test_auth.py`
- `projects/telegram-bot/tests/test_commands.py`
- `projects/telegram-bot/tests/test_config.py`
- `projects/telegram-bot/tests/test_http_opencode_client.py`
- `projects/telegram-bot/tests/test_main.py`
- `projects/telegram-bot/tests/test_mock_integration.py`
- `projects/telegram-bot/tests/test_models.py`
- `projects/telegram-bot/tests/test_opencode_client.py`
- `projects/telegram-bot/tests/test_opencode_sse.py`
- `projects/telegram-bot/tests/test_persistence.py`
- `projects/telegram-bot/tests/test_supervisor.py`
- `projects/telegram-bot/tests/test_telegram_bot.py`
- `coordination/agents/telegram.md`

## Tests and Checks

Executed from `projects/telegram-bot` unless noted:

- `uv sync` — no dependency changes needed (stdlib sqlite3 used).
- `uv run pytest -q` — `169 passed, 11 skipped in 3.24s` (all live-mock integration tests skipped cleanly without `OPENCODE_MOCK_BASE_URL`).
- Live mock integration run: started `projects/opencode-mock` via `.venv/bin/uvicorn opencode_mock.main:app --host 127.0.0.1 --port <ephemeral>` with `OPENCODE_MOCK_ENABLE_ADMIN=true OPENCODE_MOCK_SUCCESS_DELAY=0.02 OPENCODE_MOCK_FAILURE_DELAY=0.02 OPENCODE_MOCK_SLOW_DELAY=0.3`; ran `OPENCODE_MOCK_BASE_URL=http://127.0.0.1:<port> uv run pytest tests/test_mock_integration.py -q` — `11 passed in 2.72s`; mock terminated cleanly and no process remained.
- `uv run ruff check .` — `All checks passed!`
- `uv run ruff format --check .` — `28 files already formatted`
- `uv run python -m telegram_supervisor.main --help` — exit 0, no config required.
- Missing-config `uv run python -m telegram_supervisor.main --check-config` — exit 2, safe missing-field errors, no secrets.
- Valid-config `uv run python -m telegram_supervisor.main --check-config` — exit 0, prints `Configuration valid: authorized_users=1; projects=[blender]`; no network/polling.

Integration coverage: client contract tests (info, sessions, success/slow/failure/never-complete, SSE/filtering, interrupt, messages, errors) plus supervisor end-to-end success result, failure error, never-complete interrupt + slot release, cross-project concurrency + same-project serialization, and terminal recovery reconciliation.

Unit coverage: persistence round-trips/errors, FIFO/serialization/concurrency, no duplicate dispatch/no prompt retry, session/prompt failures, success/failure/interrupt/reconciliation, interrupt reject/error revert, queued cancellation, dispatching cancellation rejection, external interrupted event, callback failure/secret redaction, shutdown cleanup/active state preservation, recovery cases (queued requeue, dispatch-unknown failure, terminal reconcile, active monitor reattach, unreachable retry, interrupting recovery), command parsing/authorization/service/formatting, and PTB handler registration without network.

## Known Limitations

- Validated against repository mock only; live real OpenCode instance validation remains pending.
- `ProjectConfig.default_model` and `execution_timeout_seconds` are configured but not yet applied by dispatch/monitoring.
- Telegram notifications assume private chats where requester Telegram user ID equals chat ID; group chats are not supported/stored.
- Client message parsing models the accepted mock variants (`user`, `assistant`, `idle`); other real OpenCode message variants may need extension.
- Initial recovery reconciliation awaits one `get_session` attempt per active persisted task; if OpenCode is unreachable at startup, retry continues in background with status/slot held for the configured request timeout/reconnect delay.
- Recovery does not redispatch unconfirmed prompts; `DISPATCHING` sessions without confirmed terminal outcome are failed as outcome unknown after restart.
- No full server event history/message contents are persisted beyond task result/error metadata.

## Blockers

None for Phase D; awaiting main-agent review and end-to-end validation against existing real OpenCode environments.

## Interface Proposals

None. Implemented against accepted `coordination/INTERFACES.md`; mock admin used only in gated integration test setup.

## Handoff Notes

- Supervisor is independent of Telegram and testable with fake clients; `Supervisor` accepts either a sequence of `ProjectConfig` or `Settings`.
- Read-only accessors (`get_task`, `list_tasks`, `list_projects`) are synchronous; `start`, `shutdown`, `submit_task`, `request_interrupt`, `cancel_task`, and `wait_for_task` are async.
- `request_interrupt`/`cancel_task` return promptly after processing the OpenCode interrupt response; terminal `INTERRUPTED` is confirmed by the monitor and `wait_for_task`/notifications.
- For a real deployment, set `SUPERVISOR_DATABASE_PATH` to persistent storage; for live mock testing start mock with admin enabled and `OPENCODE_MOCK_SLOW_DELAY` > 0 (README command).
