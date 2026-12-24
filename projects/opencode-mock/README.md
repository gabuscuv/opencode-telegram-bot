# OpenCode API Mock

A lightweight, deterministic mock server implementing the subset of the OpenCode HTTP API required by the Telegram Supervisor.

Its purpose is to provide a local development and testing environment without requiring real OpenCode instances, LLM providers, or development environments.

## Responsibilities

The mock server is responsible for:

- Exposing the required OpenCode-compatible HTTP endpoints.
- Simulating session creation and retrieval.
- Accepting prompt submissions.
- Simulating asynchronous execution.
- Publishing execution events through Server-Sent Events (SSE).
- Supporting execution interruption.
- Providing deterministic execution scenarios.

It is a testing utility, not a replacement for OpenCode.

## API Contract

The target API version is OpenCode **2.6.7**.

The authoritative specification is located at:

```text
../../contracts/opencode/2.6.7/openapi.json
```

The mock must follow this specification for all implemented endpoints.

Only implement endpoints required by the Telegram Supervisor.

Do not attempt to reproduce the entire OpenCode API.

## Implemented API Subset

| Operation | Endpoint | Success response |
|---|---|---|
| Server information | `GET /api/info` | `ServerInfo` directly (no `data` wrapper): `version`, `pid`, `hostname`, `urls`, `paths.tmp` |
| Active sessions | `GET /api/session/active` | `{"data": {"ses_N": {"type": "running"}, ...}}` for sessions with an active execution; missing sessions are idle |
| Session listing | `GET /api/session` | `SessionsResponse` with `data` and `cursor: {"previous": null, "next": null}` |
| Session creation | `POST /api/session` | `{"data": Session.Info}` |
| Session retrieval | `GET /api/session/{sessionID}` | `{"data": Session.Info}` |
| Session messages | `GET /api/session/{sessionID}/message` | `SessionMessagesResponse` with `data` and `cursor: {"previous": null, "next": null}` |
| Prompt submission | `POST /api/session/{sessionID}/prompt` | `{"data": Session.Inbox.User}` |
| Event stream | `GET /api/event` | `text/event-stream` SSE frames |
| Interruption | `POST /api/session/{sessionID}/interrupt` | `{"interrupted": bool}` directly (no `data` wrapper) |

Implemented behavior details:

- Session IDs must start with `ses` (`^ses`). Invalid IDs return HTTP `400` `InvalidRequestError`; valid but unknown IDs return HTTP `404` `SessionNotFoundError`.
- `GET /api/session/active` returns active session IDs mapped to `{"type": "running"}` while an execution task is active; completed/interrupted/failed/idle sessions are absent.
- `GET /api/session` supports optional `limit`, `order` (`asc`/`desc`, default `desc`), `search` (case-insensitive title contains with `%`/`_` wildcards), `parentID` (`ses...` or `null`), `archived`, `directory`, `project`, and `subpath` query parameters. Non-null `cursor` values return HTTP `400` `InvalidCursorError`; pagination cursors are always `null`.
- `POST /api/session` accepts the documented optional fields (`id`, `parentID`, `title`, `agent`, `model`, `location`, `metadata`, `permissions`). Reusing an existing `id` returns the existing session unchanged. Child sessions inherit the parent's location and unspecified properties.
- `POST /api/session/{sessionID}/prompt` validates the documented request fields, including required `text`. The optional `id` must start with `msg_`. Reusing the same ID in the same session returns the original `Session.Inbox.User`; reusing it in another session or for another item returns HTTP `409` `ConflictError`.
- Each session supports at most one active execution. A second prompt while busy returns HTTP `409` `ConflictError`.
- `GET /api/session/{sessionID}/message` returns stored `user`, `assistant`, and `idle` messages. Optional `type`, `order` (`asc`/`desc`), and `limit` query parameters are supported. Pagination cursors are always `null`; supplying a non-null `cursor` returns HTTP `400` `InvalidCursorError`.
- `POST /api/session/{sessionID}/interrupt` accepts optional `resume=true|false`. It cancels an active execution, records an `interrupted` idle message and outcome, emits interruption/idle events, and returns `{"interrupted": true}`. When idle it returns `{"interrupted": false}`.
- Error responses use the contract's encoded shapes, for example:
  - `{"_tag": "InvalidRequestError", "message": "..."}`
  - `{"_tag": "SessionNotFoundError", "sessionID": "ses_...", "message": "..."}`
  - `{"_tag": "ConflictError", "message": "...", "resource": "ses_..."}`
  - `{"_tag": "InvalidCursorError", "message": "..."}`

The mock preserves the distinction between prompt acceptance and execution completion: prompt submission returns once the message is accepted/started, while terminal outcome is observed through events or message retrieval.

## Execution Scenarios

The mock provides deterministic scenarios for testing:

| Scenario | Expected behavior |
|---|---|
| `success` | Emits started, stores an assistant reply (`Mock reply: <prompt text>`), emits succeeded, stores a succeeded idle message, emits `session.idle` |
| `failure` | Emits started, emits failed with a `StructuredError` (`type: "mock_failure"`), stores a failed idle message with that error, emits `session.idle` |
| `slow` | Same lifecycle as `success`, delayed by the configured slow delay |
| `never_complete` | Emits started, remains active until interrupted or cancelled at shutdown |

The default scenario is `success`.

Scenario selection is mock-only and does not alter documented OpenCode request or response payloads:

- Use `Settings(default_scenario=...)` or `create_app(settings=...)` (from `opencode_mock.main`) in tests.
- When the mock admin surface is explicitly enabled, use `POST /_mock/scenario` with body `{"scenario": "<name>"}` to change the default for sessions without an override, or `{"scenario": "<name>", "session_id": "ses_..."}` to set a per-session override. The response contains `scenario`, `session_id`, `default_scenario`, and `session_scenarios`.

The admin endpoint is disabled by default. Enable it only for development/testing with `Settings(enable_admin=True)`, `create_app(..., enable_admin=True)`, or `OPENCODE_MOCK_ENABLE_ADMIN=true`. When disabled, the route is not registered (HTTP 404). Never expose it publicly.

Configuration is read from environment variables by `Settings.from_env()`:

| Variable | Default | Purpose |
|---|---|---|
| `OPENCODE_MOCK_SUCCESS_DELAY` | `0.05` | Delay before successful completion (seconds) |
| `OPENCODE_MOCK_FAILURE_DELAY` | `0.05` | Delay before failed completion (seconds) |
| `OPENCODE_MOCK_SLOW_DELAY` | `1.0` | Delay for the `slow` scenario (seconds) |
| `OPENCODE_MOCK_ENABLE_ADMIN` | `false` | Enable the `/_mock/scenario` endpoint |
| `OPENCODE_MOCK_DEFAULT_SCENARIO` | `success` | Initial default scenario |
| `OPENCODE_MOCK_VERSION` | `2.6.7` | Reported server version and event session version |
| `OPENCODE_MOCK_TMP_PATH` | `/tmp/opencode` | Reported `paths.tmp` |
| `OPENCODE_MOCK_DEFAULT_DIRECTORY` | `/tmp/opencode-mock` | Default session location directory |

## Event Simulation

`GET /api/event` returns SSE frames with `id` (`evt_...`), `event` (event type string), and `data` (JSON-encoded `V2EventEncoded` object matching the 2.6.7 schemas):

```text
id: evt_2
event: session.created
data: {"id":"evt_2","created":...,"type":"session.created","durable":{"aggregateID":"ses_1","seq":0,"version":1},"location":{"directory":"..."},"data":{...}}
```

Emitted event types and when they fire:

- `server.connected` — sent immediately to each new subscriber. It has `id`, `type`, `data.stream`, and no `created`/`durable` fields per the schema.
- `session.created` — on new session creation; includes `durable` and `location`.
- `session.inbox.enqueued` — on prompt acceptance; includes `durable`, `data.inboxID`, and `data.item`.
- `session.inbox.delivered` — when the prompt is delivered/started.
- `session.execution.started` — when execution starts.
- `session.execution.succeeded` — on successful completion.
- `session.execution.failed` — on failed completion; includes `data.error`.
- `session.execution.interrupted` — on interruption; includes `data.reason: "user"`.
- `session.idle` — after terminal outcome/interruption; per schema it has `location` but no `durable` field.

`durable` fields use `{"aggregateID": "<sessionID>", "seq": <per-session sequence starting at 0>, "version": 1}`. Event IDs are deterministic (`evt_1`, `evt_2`, ...).

The optional `types` query parameter filters subsequent events (comma-separated and/or repeated values). The initial `server.connected` event is always sent. Invalid event type values return HTTP `400` `InvalidRequestError`. Note: live OpenCode 2.6.7 rejected comma-joined `types` values; the Supervisor intentionally requests the unfiltered stream, while the mock retains filter support for its own contract tests.

Multiple SSE subscribers each receive broadcast events for all sessions. Streams are volatile: there is no event replay for events emitted before connection.

## State Management

The initial implementation uses in-memory state only:

- Independent sessions with deterministic IDs (`ses_1`, `ses_2`, ...).
- Deterministic message IDs (`msg_1`, ...), event IDs (`evt_1`, ...), and stream IDs (`stream_1`, ...).
- At most one active execution per session.
- Safe handling of concurrent HTTP requests via the single event loop and synchronous state transitions; `asyncio.Queue` fan-out for SSE subscribers.
- Active execution tasks are cancelled and awaited during application shutdown.
- No persistent database.

Restarting the mock discards all session state.

## Technology Stack

- Python 3.12+
- `uv`
- FastAPI
- Uvicorn
- Pydantic
- HTTPX
- pytest
- pytest-asyncio
- Ruff

## Development

Install dependencies:

```bash
uv sync
```

Start the mock server:

```bash
uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096
```

Enable admin routes while developing:

```bash
OPENCODE_MOCK_ENABLE_ADMIN=true uv run uvicorn opencode_mock.main:app --host 127.0.0.1 --port 4096
curl -X POST http://127.0.0.1:4096/_mock/scenario \
  -H 'content-type: application/json' \
  -d '{"scenario": "failure"}'
```

Run tests:

```bash
uv run pytest
```

Run linting and format checks:

```bash
uv run ruff check .
uv run ruff format --check .
```

Format code:

```bash
uv run ruff format .
```

## Testing

Tests verify:

- API request and response compatibility.
- Session listing filters, ordering, limits, validation, active-session reporting, and empty lists.
- Session creation and retrieval, including idempotent IDs and child sessions.
- Prompt acceptance, validation, idempotency, and busy-session conflicts.
- Asynchronous execution and separation of acceptance from completion.
- Successful, failed, slow, and non-completing execution scenarios.
- Event delivery, SSE wire format, event schema fields, filtering, and multiple subscribers.
- Execution interruption and idle interruption.
- Multiple independent concurrent sessions.
- Invalid session identifiers and missing sessions.
- Admin endpoint disabled by default and enabled behavior.
- Shutdown cleanup of active executions.

Tests do not depend on external services or real LLM providers.

## Known Limitations

- Only the endpoint subset above is implemented; session delete/patch, fork, agents, shell, permissions, and other OpenCode routes are not.
- Session listing inherits the session delete/patch/archive limitation: no session is archived in the in-memory mock, so `archived=true` returns an empty list.
- Attachments in prompts are validated for the documented top-level shapes but are not materialized or stored in message payloads.
- `resume: false` stores the inbox item and returns it without starting execution; that pending item is not automatically delivered by later prompts.
- Message pagination cursors are always `null`; cursor-based pagination is not implemented.
- No authentication is implemented; Basic Auth headers from clients are ignored.
- No event replay/history; late SSE subscribers miss prior events.
- Mock timestamps are wall-clock values rather than simulated clocks.
- Shutdown cancels active executions without emitting terminal events.

## Scope Restrictions

Keep this project deliberately small.

Do not implement:

- Telegram functionality.
- Task scheduling or queues.
- Supervisor logic.
- Persistent databases.
- Docker management.
- Blender or .NET integration.
- Filesystem or shell simulation.
- Real LLM calls.
- Model-provider emulation.
- Web dashboards.
- MCP servers.

The mock exists exclusively to validate the supervisor's interaction with the OpenCode HTTP API.
