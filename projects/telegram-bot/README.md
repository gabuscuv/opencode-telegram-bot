
# Telegram Supervisor

The Telegram Supervisor is the user-facing interface and orchestration component of the OpenCode Supervisor repository.

It allows authorized users to submit development tasks to configured OpenCode instances, monitor their execution, interrupt running tasks, and receive execution results through Telegram.

## Responsibilities

The Telegram Supervisor is responsible for:

- Receiving and validating Telegram commands.
- Restricting access to authorized Telegram users.
- Managing configured OpenCode projects.
- Dispatching user-requested tasks.
- Maintaining independent execution queues per project.
- Monitoring OpenCode sessions and execution events.
- Handling task failures and interruptions.
- Reporting execution status and results to Telegram.
- Persisting task and session metadata.

It does not implement the development work itself. OpenCode agents remain responsible for executing the requested tasks.

## Current Implementation Status

Implemented:

- Environment-based configuration loading and validation with `pydantic-settings`.
- Internal project configuration and task models with the documented lifecycle states and explicit transition validation, including persisted assistant result, derived completion report, and error fields.
- SQLite task persistence using Python's standard `sqlite3` module (with backward-compatible schema migration for `completion_report`).
- Telegram user allowlist authorization logic, independent of Telegram network calls.
- OpenCode HTTPX client (`HttpOpenCodeClient`) implementing the accepted OpenCode 2.6.7 subset: server info, session list/create/get, prompt acceptance, message retrieval (with limit/order/type/cursor parameters), interruption, and SSE event subscription.
- Typed message parsing for user, assistant (text, reasoning, tool blocks with text/file output, tolerant unknown-block preservation), idle, system, synthetic, skill, shell, compaction, agent/model/location switch, and unknown message variants.
- Async supervisor core with per-project FIFO queues, one active task per project, concurrent execution across projects, dispatch, lifecycle monitoring, interruption/cancellation, reconnect/reconciliation, startup recovery, project availability probing, and read-only session/history routing.
- Completion processing that prioritizes the final assistant response, extracts files, commands/tests, errors, warnings, and incomplete-summary notes from session history, and never fails a succeeded task because message retrieval/parsing failed.
- Independent proactive session event monitor (`SessionEventMonitor`) connecting to each configured OpenCode instance's global `/api/event` SSE stream, with baseline suppression on startup, bounded exponential-backoff reconnection + jitter, reconnect reconciliation via session-list/active-session APIs, durable SQLite notification deduplication, supervisor-managed session suppression, and proactive Telegram notifications for external/TUI session creation, execution start, and execution completion/failure/interruption.
- Telegram command parsing/handling (`/start`, `/help`, `/projects`, `/task`, `/status`, `/cancel`, `/sessions`, `/session`, `/history`) with authorization enforced before every command, HTML escaping, long-message splitting, numbered per-user/per-project session selection, proactive session notifications to authorized users, and thin python-telegram-bot wiring with completion notifications.
- Entry point that validates configuration on `--check-config`, or starts Telegram polling with clean supervisor/store shutdown on normal invocation.

Known limitations:

- Validated against the local `opencode-mock`; active-session state, mixed-content parsing, and recovery behavior have not yet been validated against live real OpenCode instances. External TUI session activity detection relies on the documented 2.6.7 `GET /api/session/active` endpoint; if that endpoint is unavailable, sessions display `UNKNOWN` rather than a guessed state. The previously exposed Telegram bot token must be rotated via BotFather and updated in production secrets.
- `default_model` and `execution_timeout_seconds` are configured/stored but not yet used by dispatch/monitoring.
- Telegram replies/notifications assume private chats where the requester's Telegram user ID equals the chat ID. Group-chat chat IDs are not stored.
- Session selection uses typed session numbers scoped to the authorized user and project plus full session IDs; inline-keyboard callbacks are not implemented.
- Message history pagination exposes configurable limits (up to 50 messages) rather than cursor navigation; OpenCode remains the source of truth for sessions and message history. `/sessions` latest-message lookup is bounded to one message per listed session with at most five concurrent requests.
- Proactive session monitoring is validated against the local mock only, not a live OpenCode 2.6.7 instance. OpenCode 2.6.7's global `/api/event` stream is per server process and volatile (no replay); project identity comes from the configured instance/subscription, not a Supervisor project ID in event metadata. Event origin is classified as `Supervisor-managed` (task association or `Supervisor task ...` title) or `External / origin unknown`; OpenCode does not reliably prove TUI versus other external clients. Startup baseline suppresses historical notifications; short disconnect gaps may miss intermediate events and are reconciled from session/active-session APIs where possible. If the same OpenCode server is configured under multiple project IDs, each configured project subscription maps/duplicates its own notifications. Notification dedup keys are persisted in `processed_notifications` in the Supervisor SQLite database.
- Tool names/input shapes beyond the 2.6.7 contract are inspected heuristically for files/commands; unknown assistant content blocks are preserved as unsupported markers and reported as warnings rather than silently discarded.
- No web dashboard, Docker lifecycle management, direct workspace access, or autonomous task generation.

## Design Principles

### User-controlled execution

The supervisor must only execute tasks explicitly requested by the user.

It must not:

- Invent development tasks.
- Autonomously initiate work.
- Modify project requirements without approval.
- Automatically retry failed tasks without an explicit policy.

### Independent project execution

Each configured OpenCode project has its own execution queue.

Different projects can execute tasks concurrently, but each project can have at most one active task.

For example:

```text
Blender
  [Task A] RUNNING
  [Task B] QUEUED
  [Task C] QUEUED

.NET
  [Task D] RUNNING
  [Task E] QUEUED
```

### API-based communication

All OpenCode communication must go through its HTTP API.

The supervisor must not:

- Access OpenCode workspaces directly.
- Execute commands inside OpenCode containers.
- Require Docker socket access.
- Modify existing OpenCode container configurations.

## Supported OpenCode Operations

The integration targets OpenCode 2.6.7.

The supervisor should implement only the API operations it actually needs:

- Retrieve server information.
- Create and retrieve sessions.
- Submit prompts.
- Monitor execution events.
- Retrieve session messages.
- Interrupt active executions.

Refer to the authoritative API specification:

```text
../../contracts/opencode/2.6.7/openapi.json
```

Prompt submission acceptance must be distinguished from actual task completion.

## OpenCode Client

`HttpOpenCodeClient` (in `telegram_supervisor.opencode_client`) is constructed from a `ProjectConfig` and optionally an HTTPX transport for tests. It implements the accepted endpoints:

| Client method | HTTP operation | Parsed result |
|---|---|---|
| `get_server_info` | `GET /api/info` | `ServerInfo` direct object |
| `list_sessions` | `GET /api/session` (optional `limit`, `order`, `search`, `parentID`, `archived`, `directory`, `project`, `subpath`, `cursor`) | `SessionList` from `{"data": [...], "cursor": ...}` |
| `get_active_sessions` / `list_active_sessions` | `GET /api/session/active` | Mapping of active session IDs to status type (`running`) from `{"data": {...}}` |
| `create_session(title=...)` | `POST /api/session` with `{}` or `{"title": ...}` | `SessionInfo` from `{"data": ...}` |
| `get_session` | `GET /api/session/{sessionID}` | `SessionInfo` including optional `outcome` |
| `send_prompt` | `POST /api/session/{sessionID}/prompt` with `{"text": prompt}` | `InboxUser` acceptance from `{"data": ...}`; not completion |
| `get_messages` | `GET /api/session/{sessionID}/message` (optional `limit`, `order`, `type`, `cursor`) | `SessionMessages` with typed messages and cursor |
| `interrupt(resume=...)` | `POST /api/session/{sessionID}/interrupt`, optional `resume=true\|false` | Direct `interrupted` boolean |
| `subscribe_events(types=...)` | `GET /api/event` with no query (complete SSE stream); optional `types` argument is accepted for compatibility and ignored | Async iterator of `OpenCodeEvent`; callers filter locally |

Details:

- **Session state separation:** `SessionInfo.outcome` only records a terminal outcome (`succeeded`, `failed`, `interrupted`) and is optional; it is not a current-running flag. `get_active_sessions()` calls `GET /api/session/active`, whose documented semantics are "sessions whose agent is running right now"; sessions absent from the result are idle. `session_state.resolve_session_activity` derives `RUNNING`, `IDLE`, `COMPLETED`, `INTERRUPTED`, `FAILED`, or `UNKNOWN`. If the active-session query fails/unavailable, current activity is `UNKNOWN` (with any recorded outcome preserved separately), never assumed finished. Timestamps are used only for display/activity time, not completion inference.
- Assistant messages support the 2.6.7 content-block union: `text`, `reasoning`, and `tool` blocks. Tool states accept streaming/running/completed/error payloads with text/file output. `AssistantMessage.text` joins only ordinary text blocks; `reasoning_text`, `tool_parts`, and `unsupported_content_types` expose non-text content.
- Unknown assistant content-block types and unknown session message variants are preserved as unsupported markers (with warnings for content blocks) instead of failing the whole response. Malformed required fields still raise `OpenCodeProtocolError` with the validation location.
- `user`, `assistant`, `idle`, `system`, `synthetic`, `skill`, `shell`, `compaction`, `agent-switched`, `model-switched`, and `location-switched` message variants are modeled; `SessionMessages.assistant_texts` and `latest_idle` remain convenience properties.
- Session operations are routed through the client for the selected project only. Session metadata/message history remain in OpenCode; the supervisor stores only task metadata and derived completion details.
- Completion handling prioritizes the final assistant text, extracts modified files, commands/tests and outcomes, tool/session warnings, and records an explicit incomplete-summary note when the final response is unavailable. A message retrieval/parsing failure logs diagnostics and never fails an otherwise succeeded task.
- SSE frames are parsed from standard `id`/`event`/`data` fields. `OpenCodeEvent` exposes `id`, `type`, `data`, optional `created`/`durable`/`location`, and `session_id`/`error` helpers.
- Errors are explicit: `OpenCodeError` base, `OpenCodeConnectionError`, `OpenCodeTimeoutError`, `OpenCodeHTTPError` (preserving `status_code`, `tag`, `message`, and parsed `body`), and `OpenCodeProtocolError` for malformed responses or SSE frames.
- Basic Auth is used only when both project `username` and `password` are configured. Credentials and authorization headers are never included in exception messages or client reprs.
- Regular requests use `request_timeout_seconds`. SSE connections use that value for connect/write/pool timeouts but disable the read timeout (`None`) to avoid terminating legitimate long executions with no heartbeat frames. Callers can cancel the stream or close it with `aclose()`.
- The client can be closed with `await client.aclose()` or used as an async context manager. Prompt submission is never automatically retried. The client never calls mock-only admin endpoints.

## Supervisor Runtime

`Supervisor` (in `telegram_supervisor.supervisor`) coordinates tasks independently of Telegram:

- Construction: `Supervisor(projects_or_settings, store, *, client_factory=None, on_task_change=None, reconnect_delay=0.5)`. The default client factory builds one `HttpOpenCodeClient` per `ProjectConfig`. Use `async with supervisor:` or `await start()`/`await shutdown()`, then `submit_task`, `get_task`, `list_tasks`, `cancel_task`/`request_interrupt`, and `wait_for_task`. Read-only lookups (`get_task`, `get_task_by_session`, `list_tasks`, `list_projects`) are synchronous; lifecycle, task actions, availability probing (`project_statuses`), and session inspection (`list_sessions`, `get_session`, `get_messages`) are asynchronous.
- **Session inspection:** `list_sessions(project_id, ...)`, `get_active_sessions(project_id)`, `inspect_sessions(project_id, ...)`, `get_session_overview(project_id, session_id, ...)`, `get_session(project_id, session_id)`, and `get_messages(project_id, session_id, ...)` route to that project's configured OpenCode client only. `inspect_sessions`/`get_session_overview` return `SessionOverview` with session metadata, resolved execution activity, and a best-effort latest message (bounded retrieval, max 5 concurrent session message calls). They never fabricate supervisor tasks for externally created sessions; `get_task_by_session` identifies matching supervisor tasks when they exist.
- **Proactive session monitoring:** `SessionEventMonitor` (in `session_monitor.py`) runs an independent task per configured project/instance and subscribes to the unfiltered `GET /api/event` SSE stream (no query parameters). It is separate from task dispatch/monitoring and filters events locally against the explicit lifecycle allowlist (`session.created`, execution started/succeeded/failed/interrupted, `session.idle`), handling `server.connected` as a connection event and ignoring unrelated/unknown event types at DEBUG level. Client-side validation checks each relevant event's sessionID/title/projectID/error/reason fields according to its event schema and logs malformed events without terminating the stream. On initial connection it establishes a silent baseline from session-list/active-session APIs so historical sessions are not notified. On reconnect it reconciles new sessions, newly active sessions, and disappeared active sessions with terminal outcomes where available. It uses bounded exponential backoff with jitter, logs malformed stream failures and reconnects, and persists notification dedup claims in a `processed_notifications` SQLite table. Notifications for supervisor-managed sessions are suppressed (existing task lifecycle/notifications own those), while external/TUI session created, execution started, and execution succeeded/failed/interrupted notifications are delivered to all authorized Telegram users in HTML format with escaped dynamic values.
- **Proactive notification state:** `NotificationStateStore` (in `notification_state.py`) owns the `processed_notifications` table in the Supervisor database path. Event-ID-based keys suppress duplicate live events; session creation uses a semantic per-session key; reconnect snapshot notifications are bounded by in-memory active-session transitions and the initial baseline. Callback/Telegram delivery failures are logged and never stop the monitor.
- **Inline session actions:** Proactive notifications attach an `Inspect session` / `Recent history` inline keyboard via `telegram_callbacks.py`. Callback data uses a compact direct format when ASCII and <=64 bytes, otherwise a bounded in-memory token reference (excluding unencoded long/Unicode IDs). `CallbackQueryHandler` acknowledges every callback, validates authorization, project/session and callback format, and reuses the existing `/session` and `/history` command service paths. History is fetched only when the history button is pressed. Pending token buttons become expired after a bot restart (a friendly message is returned); direct callbacks remain stateless. Completion notifications prioritize concise outcome metadata and only include final assistant text when `SUPERVISOR_NOTIFICATION_INCLUDE_SUMMARY=true`, with fenced code blocks stripped, reasoning/tool output excluded, and length capped by `SUPERVISOR_NOTIFICATION_SUMMARY_MAX_CHARS`.
- **Per-project execution:** each project has one FIFO queue and one active execution slot. Different projects run concurrently in independent asyncio worker tasks; queued tasks in the same project wait until the active task reaches and persists a terminal state.
- **Dispatch and monitoring:** `QUEUED -> DISPATCHING`, create session and store its ID, subscribe to `/api/event` and wait for the initial event before `send_prompt`, then monitor events for the task's session ID. `session.execution.started` transitions to `RUNNING`; terminal events finalize `SUCCEEDED` (final assistant text stored as `result`, derived details stored as `completion_report`), `FAILED` (with structured error text), or `INTERRUPTED`.
- **Reconnect/reconciliation:** stream end, `session.idle`, or disconnect triggers reconciliation through `get_session`/`get_messages`; `get_active_sessions` gates idle-message fallback so historical idle messages cannot finalize a currently active execution, and unavailable active state is treated as unknown (retry/hold) rather than finished. Communication failures during reconciliation retry with `reconnect_delay` without releasing the active slot or falsely marking task terminal.
- **Interruption/cancellation:** `/cancel` or `cancel_task` cancels `QUEUED` tasks without dispatch and interrupts `RUNNING` tasks (`RUNNING -> INTERRUPTING`, then `INTERRUPTED` confirmed by events or reconciliation). If interruption is rejected or fails, status reverts to `RUNNING` and monitoring continues. Cancelling a task in `DISPATCHING` is rejected because the lifecycle defines no transition; interrupting terminal tasks raises a clear state error.
- **Restart recovery:** queued tasks are re-enqueued FIFO by creation time; persisted `DISPATCHING` tasks are reconciled: active sessions transition to `RUNNING` and resume monitoring, terminal outcomes/idle messages finalize normally, and only confirmed inactive sessions without a terminal outcome are failed as "outcome unknown after restart" without redispatching. If active-session state is unavailable, recovery retries while holding the persisted non-terminal state instead of marking finished. Active `RUNNING`/`INTERRUPTING` tasks with session IDs are reconciled or reattached to monitoring. If OpenCode is unreachable, status and slot are held and reconciliation retries rather than redispatching.
- **Shutdown:** cancels worker tasks, closes active event streams/clients, and closes the store. Persisted active tasks are not falsely marked terminal.
- **Errors/secrets:** task errors carry stage context and redacted/sanitized OpenCode diagnostics (safe base URL with credentials/query secrets removed, method/path, status/response excerpt, connection category/cause, timeout, retry status) and configured passwords are redacted before persistence/logging/notifications. Invalid Telegram HTML is validated per chunk before sending; a global Telegram application error handler logs sanitized tracebacks with update/user/chat/command context and sends a safe fallback reply. Notification delivery failures are logged with context and never change the underlying task result.
- **Logging:** task lifecycle, session discovery, and error logs use contextual key-value fields; `SUPERVISOR_LOG_LEVEL` (default `INFO`) controls timestamped output suitable for `docker compose logs`. A pre-emission `RedactingLogFilter` is installed on `httpx`, `httpcore`, `telegram`, and root handlers so Telegram bot tokens embedded in URLs, authorization headers, sensitive query values, configured passwords, and exception tracebacks are redacted before any log handler formats them. Routine HTTP INFO logs (such as Telegram `getUpdates` polling) are suppressed at `INFO`; sanitized HTTP/OpenCode request diagnostics with method, host/path, status, duration, and project context remain available at `DEBUG`.

## Telegram Commands and Entry Point

Commands are parsed/authorized by `telegram_supervisor.commands.CommandService` (no Telegram network required) and wired through `python-telegram-bot` in `telegram_supervisor.telegram_bot`:

| Command | Behavior |
|---|---|
| `/start` | Welcome message and quick guide to projects, tasks, status, cancel, sessions, and history. |
| `/help` | Organized command reference with examples (projects, task management, session inspection). |
| `/projects` | Probe configured OpenCode instances for reachability/version and show active/queued task counts per project. |
| `/task <project> <prompt>` | Queue a user-requested task for a configured project. |
| `/status [task_id]` | Show one task (ID, project, status, prompt, timestamps, session, result/details, error) or list the user's recent tasks. |
| `/cancel <task_id>` | Cancel a queued task or interrupt a running task (owner-scoped). |
| `/sessions <project> [limit]` | List recent sessions for that project's OpenCode instance with title, State (`RUNNING`/`IDLE`/`COMPLETED`/`INTERRUPTED`/`FAILED`/`UNKNOWN`), origin, created/last-activity timestamps, session ID, recorded outcome, activity note for unknown state, and bounded latest-message summary. |
| `/session <project> <session_id\|number>` | Show session metadata with separate Existence, Execution activity, Last recorded outcome, Origin, Associated Supervisor task, timestamps, latest message, and summary. |
| `/history <project> <session_id\|number> [limit]` | Show the latest messages in chronological order with readable text, reasoning, tool/file content, and timestamps, plus title/activity when metadata is available. |

Every command checks the authorized Telegram user allowlist first; unauthorized or missing users receive a denial and cause no supervisor action. All replies/notifications use Telegram HTML parse mode through the centralized `telegram_formatting` utilities: trusted formatting is built with helpers (`bold`, `code`, `link`, etc.), dynamic content is escaped, and every chunk is validated independently before sending. Long replies are split below the Telegram limit with HTML tags/entities kept intact and tags rebalanced across chunks. Failed OpenCode/session operations return a user-friendly diagnostic summary (project/target instance/endpoint/category/details/advice) without raw tracebacks, while a global Telegram error handler catches unexpected handler errors, logs a sanitized traceback with update/user/chat/command context, and sends a safe fallback message. Unknown projects list available projects, and invalid/missing arguments return clear usage or validation messages. `/sessions` results are numbered in memory per authorized user and project so `/session` and `/history` can accept a number; this selection is not persisted and never crosses users or projects. Terminal notifications are sent to the requesting user ID as the chat ID (private-chat assumption). A queued-task acknowledgement is sent immediately and one detailed terminal notification is sent on completion/failure/interruption/cancellation.

### Production Docker Compose restart

From the directory containing the production `docker-compose.yml`/`compose.yaml` (replace `telegram-supervisor` if your service uses another name):

```bash
docker compose config --services
docker compose build --no-cache telegram-supervisor
docker compose up -d --force-recreate telegram-supervisor
docker compose ps telegram-supervisor
docker compose logs -f --tail=200 telegram-supervisor
```

## Configuration

Configuration is supplied through process environment variables. The application does not automatically load a `.env` file; `.env.example` is a template for your shell or deployment environment. Never commit real credentials.

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram bot token. Stored as a secret and never logged. |
| `TELEGRAM_AUTHORIZED_USER_IDS` | Yes | Comma-separated, unique, positive Telegram user IDs allowed to control the bot. |
| `OPENCODE_PROJECTS` | Yes | JSON array containing at least one project definition. Project IDs must be unique. |
| `SUPERVISOR_DATABASE_PATH` | No | SQLite database file path for task metadata; defaults to `supervisor.db`. |
| `SUPERVISOR_LOG_LEVEL` | No | Application log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`); defaults to `INFO`. |
| `SUPERVISOR_PROACTIVE_SESSION_NOTIFICATIONS` | No | Enable proactive Telegram notifications for externally/TUI-created sessions and executions; defaults to `true`. |
| `SUPERVISOR_NOTIFICATION_INCLUDE_SUMMARY` | No | Include a truncated final-assistant summary in proactive completion notifications; defaults to `false` (metadata/outcome only). Reasoning, tools, and fenced code blocks are never included. |
| `SUPERVISOR_NOTIFICATION_SUMMARY_MAX_CHARS` | No | Maximum length of an included completion summary (1–4000; default `500`). |

Each entry in `OPENCODE_PROJECTS` accepts:

| Field | Required | Description |
|---|---|---|
| `id` | Yes | Unique project ID matching `^[a-z0-9][a-z0-9_-]*$`. |
| `base_url` | Yes | HTTP or HTTPS base URL of the OpenCode instance. |
| `username` | No | HTTP Basic Authentication username. Must be paired with `password`. |
| `password` | No | HTTP Basic Authentication password. Stored as a secret. Must be paired with `username`. |
| `default_model` | No | Optional default model identifier for this project. |
| `request_timeout_seconds` | No | Per-request timeout; default `30`, greater than `0` and at most `600`. |
| `execution_timeout_seconds` | No | Execution timeout; default `3600`, greater than `0` and at most `86400`. |

Example:

```bash
export TELEGRAM_BOT_TOKEN='replace-with-bot-token'
export TELEGRAM_AUTHORIZED_USER_IDS='123456789,987654321'
export OPENCODE_PROJECTS='[{"id":"blender","base_url":"http://opencode-blender:4096","username":"opencode","password":"replace-with-password"},{"id":"dotnet","base_url":"http://opencode-dotnet:4096"}]'
```

Secrets are wrapped in `SecretStr` and excluded from safe summaries and error formatting. Credentials must never be committed or exposed in Telegram messages or logs.

## Project Layout

```text
projects/telegram-bot/
├── pyproject.toml
├── .env.example
├── src/telegram_supervisor/
│   ├── __init__.py
│   ├── auth.py             # Allowlist authorization logic
│   ├── commands.py         # Telegram command parser and CommandService
│   ├── config.py           # Settings and project configuration models
│   ├── diagnostics.py      # URL/secret redaction and user-facing diagnostics
│   ├── main.py             # Entry point (--check-config or polling)
│   ├── models.py           # Task model and lifecycle transitions
│   ├── notification_state.py # SQLite dedup state for proactive notifications
│   ├── opencode_client.py  # OpenCode protocol and HTTPX client
│   ├── opencode_errors.py  # Rich OpenCode client exceptions
│   ├── opencode_models.py  # Typed OpenCode response/event models
│   ├── persistence.py      # SQLite TaskStore
│   ├── session_history.py  # Completion analysis and readable message history
│   ├── session_monitor.py  # Independent OpenCode SSE proactive notification monitor
│   ├── session_state.py    # Session activity resolution separate from task state
│   ├── supervisor.py       # Queues, dispatcher, monitor, recovery, session access
│   ├── telegram_bot.py     # Thin python-telegram-bot wiring + global error handler
│   └── telegram_formatting.py # Central HTML escaping, validation, long splitting
├── tests/
└── uv.lock
```

Task persistence stores task/session metadata, results/errors, and the derived completion report; it does not store full OpenCode event histories or message content.

## Technology Stack

- Python 3.12+
- `uv`
- `python-telegram-bot`
- `httpx`
- `pydantic`
- `pydantic-settings`
- SQLite
- `pytest`
- `pytest-asyncio`
- Ruff

Prefer asynchronous APIs for Telegram updates, HTTP communication, and execution monitoring.

## Development

Install dependencies:

```bash
uv sync
```

Validate configuration and exit without connecting to Telegram or OpenCode:

```bash
uv run python -m telegram_supervisor.main --check-config
```

Normal invocation creates the SQLite store and supervisor, starts Telegram polling, and shuts the supervisor/store down cleanly on exit:

```bash
uv run python -m telegram_supervisor.main
```

`--help` works without configuration. Normal startup requires valid Telegram/project configuration and a reachable Telegram API; tests never invoke real polling or network services.

Run tests:

```bash
uv run pytest
```

Run linting:

```bash
uv run ruff check .
```

Check formatting:

```bash
uv run ruff format --check .
```

Format code:

```bash
uv run ruff format .
```

## Testing

The supervisor is testable without running real OpenCode instances or a Telegram connection.

Unit tests use `httpx.MockTransport` and a deterministic in-memory OpenCode client fake. Coverage includes configuration validation, secret masking/redaction, authorization, task lifecycle models, SQLite persistence round-trips/schema migration, FIFO queues, per-project serialization, cross-project concurrency, dispatch/monitoring events, failure/timeout/no-retry behavior, interruption/cancellation, disconnect reconciliation, callback failure handling, shutdown cleanup, restart recovery, command parsing/service behavior, project availability reporting, numbered session selection/scoping, session list/session/history formatting and limits, mixed/non-text message parsing and completion extraction, retrieval failure resilience, HTML escaping and multi-message splitting, proactive session event monitoring (TUI session creation, execution lifecycle, multiple executions, duplicate suppression, persistent dedup, unknown events, disconnect/reconnect/backoff, startup baseline suppression, supervisor-managed suppression, multiple instances, callback/Telegram delivery failures), application handler registration, and the OpenCode HTTP/SSE client contracts.

Live mock integration tests are in `tests/test_mock_integration.py` and are skipped unless `OPENCODE_MOCK_BASE_URL` is set. Run the mock separately with admin enabled for scenario selection (use a non-zero slow delay so concurrency can be observed), then run the integration tests:

```bash
# Terminal 1: projects/opencode-mock
OPENCODE_MOCK_ENABLE_ADMIN=true OPENCODE_MOCK_SLOW_DELAY=0.3 uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096

# Terminal 2: projects/telegram-bot
OPENCODE_MOCK_BASE_URL=http://127.0.0.1:4096 uv run pytest tests/test_mock_integration.py -q
```

Integration tests exercise client contracts and supervisor end-to-end flows: server info, sessions, success/slow/failure/never-complete scenarios, event lifecycle delivery, messages/result retrieval, interruption, cross-project concurrency, same-project serialization, and terminal recovery reconciliation. Normal `uv run pytest` runs without the mock and reports integration tests as skipped. Mock-only admin endpoints are used only by integration tests for scenario selection.

Planned validation still includes real existing OpenCode instances and broader message/event compatibility outside the accepted mock subset.

## Scope Restrictions

This project must remain focused on task supervision.

Do not introduce unrelated functionality such as:

- Autonomous AI planning.
- Multi-agent orchestration.
- Development environment provisioning.
- Docker container lifecycle management.
- Workspace or source-code editing.
- Web dashboards.
- Additional communication platforms.

Implement additional capabilities only when explicitly requested.

