# Mock Agent Status

## Ownership

`projects/opencode-mock/**`

## Current State

Implementation complete and verified; ready for main agent review and integration acceptance.

## Current Task

Done: OpenCode 2.6.7 mock API subset, deterministic scenarios, SSE, tests, and documentation.

## Completed Work

- Inspected `contracts/opencode/2.6.7/openapi.json` and verified exact paths, request/response schemas, error encodings, SSE envelope, and event payloads.
- Implemented the minimal OpenCode 2.6.7 HTTP API mock under `projects/opencode-mock/src/opencode_mock/`.
- Implemented deterministic in-memory sessions/messages, async execution lifecycle, interruption, SSE event broadcast/filtering, and mock-only admin scenario control.
- Added automated tests (30 passing) using pytest/pytest-asyncio, including loopback Uvicorn SSE tests.
- Verified local Uvicorn startup, `/api/info`, session creation, SSE initial event, and clean shutdown.
- Updated `projects/opencode-mock/README.md` with implemented endpoints, scenarios/admin configuration, settings, and limitations.

## Files Changed

- `projects/opencode-mock/pyproject.toml`
- `projects/opencode-mock/README.md`
- `projects/opencode-mock/src/opencode_mock/__init__.py`
- `projects/opencode-mock/src/opencode_mock/config.py`
- `projects/opencode-mock/src/opencode_mock/errors.py`
- `projects/opencode-mock/src/opencode_mock/events.py`
- `projects/opencode-mock/src/opencode_mock/models.py`
- `projects/opencode-mock/src/opencode_mock/routes.py`
- `projects/opencode-mock/src/opencode_mock/state.py`
- `projects/opencode-mock/src/opencode_mock/main.py`
- `projects/opencode-mock/tests/__init__.py`
- `projects/opencode-mock/tests/conftest.py`
- `projects/opencode-mock/tests/helpers.py`
- `projects/opencode-mock/tests/test_api.py`
- `projects/opencode-mock/tests/test_scenarios.py`
- `projects/opencode-mock/tests/test_sse.py`
- `projects/opencode-mock/tests/test_admin.py`
- `coordination/agents/mock.md`

## Implemented Endpoints and Exact Schemas

Module app: `opencode_mock.main:app`; factory: `opencode_mock.main:create_app(settings: Settings | None = None, *, enable_admin: bool | None = None) -> FastAPI`.

- `GET /api/info` -> `ServerInfo` directly (no `data` wrapper): `{version, pid, hostname?, urls, paths: {tmp}}`. `version` defaults to `"2.6.7"`.
- `POST /api/session` body `SessionCreateRequest` (strict, extra rejected): optional `id` (pattern `^ses`), `parentID`, `title`, `agent`, `model`, `location`, `metadata`, `permissions`. Response `200 {"data": Session.Info}` with required `id, projectID, cost, tokens, time, location` and supported optional fields (`parentID, agent, model, outcome, title, metadata, permissions`). Existing `id` returns existing session unchanged. Child inherits parent location and unspecified properties.
- `GET /api/session/{sessionID}` -> `200 {"data": Session.Info}`; invalid `sessionID` pattern (`^ses`) -> `400 InvalidRequestError` with `field: "sessionID"`; valid unknown -> `404 SessionNotFoundError`.
- `GET /api/session/{sessionID}/message` -> `200 {"data": [Session.Message.Info...], "cursor": {"previous": null, "next": null}}`. Stored message types: `user` (`id, time, text, type, metadata?`), `assistant` (`id, time, type, agent, model, content: [{type: "text", text}], finish: "stop"`), `idle` (`id, time, type, outcome, error?`). Supports optional `type`, `order=asc|desc`, `limit`; invalid values -> `400 InvalidRequestError`; incoming `cursor` -> `400 InvalidCursorError`.
- `POST /api/session/{sessionID}/prompt` body `PromptRequest` (strict): required `text`; optional `id` (`^msg_`), `files`, `agents`, `skills`, `metadata`, `delivery` (`steer|queue`), `resume`. Response `200 {"data": Session.Inbox.User}` with `{id, sessionID, time: {created}, type: "user", payload: {text, metadata?}, delivery}`. Same prompt `id` in same session returns original item; reuse in another session or for another message ID -> `409 ConflictError`; busy session -> `409 ConflictError` with `resource: sessionID`.
- `POST /api/session/{sessionID}/interrupt` optional query `resume=true|false`; response `200 {"interrupted": bool}` directly. Invalid pattern/query -> `400 InvalidRequestError`; unknown session -> `404 SessionNotFoundError`.
- `GET /api/event` -> `text/event-stream`. Each SSE frame: `id: evt_...`, `event: <type>`, `data: <JSON V2EventEncoded>`. Initial `server.connected` always sent. Optional `types` query filter accepts comma-separated and/or repeated values; invalid types -> `400 InvalidRequestError`.
- `POST /_mock/scenario` (registered only when admin enabled) body `{"scenario": "success|failure|slow|never_complete", "session_id": optional}` -> `200 {"scenario", "session_id", "default_scenario", "session_scenarios"}`; unknown session -> `404 SessionNotFoundError`; invalid/extra body -> `400 InvalidRequestError`; disabled -> route absent (`404`).

Errors use encoded `_tag` shapes: `InvalidRequestError` (`message`, optional `kind`/`field`), `SessionNotFoundError` (`sessionID`, `message`), `ConflictError` (`message`, optional `resource`), `InvalidCursorError` (`message`). FastAPI validation is mapped to `400 InvalidRequestError` (no accidental `422`).

## Event Names and Payload Structures

All non-connected events have `id` (`^evt_`), `created` (number), `type`, `data`; `location` is `{"directory": "<path>"}`. Durable events have `durable: {"aggregateID": "<sessionID>", "seq": <per-session int starting 0>, "version": 1}`.

- `server.connected`: `{id, type: "server.connected", data: {stream: "stream_N"}}` (no `created`/`durable`, per schema).
- `session.created`: durable; `data` required `sessionID, projectID, location, slug, version` plus optional fields supported from session.
- `session.inbox.enqueued`: durable; `data: {sessionID, inboxID, item: {type: "user", payload, delivery}}`.
- `session.inbox.delivered`: durable; `data: {sessionID, inboxID}`.
- `session.execution.started` / `session.execution.succeeded`: durable; `data: {sessionID}`.
- `session.execution.failed`: durable; `data: {sessionID, error: {type: "mock_failure", message: "Mock execution failed"}}`.
- `session.execution.interrupted`: durable; `data: {sessionID, reason: "user"}`.
- `session.idle`: no `durable` (schema excludes it); `data: {sessionID}`.

## Execution Lifecycle Behavior

- Prompt acceptance emits `inbox.enqueued`, then for immediate execution emits `inbox.delivered`, stores user message, emits `execution.started`, creates async task, returns `Session.Inbox.User`.
- `success`: waits `success_delay`, stores assistant reply `Mock reply: <text>`, sets session outcome `succeeded`, emits `execution.succeeded`, stores idle message (`succeeded`), emits `session.idle`.
- `failure`: waits `failure_delay`, sets outcome `failed`, emits `execution.failed` with `StructuredError`, stores idle message with same error, emits `session.idle`.
- `slow`: same as success after `slow_delay`.
- `never_complete`: stays active awaiting cancellation until interrupted (or shutdown).
- Interrupt active: cancels task, sets outcome `interrupted`, stores idle message (`interrupted`), emits `execution.interrupted` (`reason: "user"`) then `session.idle`, awaits task cleanup, returns `interrupted: true`. Interrupt idle returns `interrupted: false` with no state change/events.
- Multiple sessions execute independently/concurrently; each session has at most one active execution.
- Lifespan shutdown cancels and awaits active execution tasks and closes SSE subscriber queues.

## Scenario Admin Mechanism

- Default scenario `success`.
- Controlled via `Settings(default_scenario=...)`, env `OPENCODE_MOCK_DEFAULT_SCENARIO`, and/or `POST /_mock/scenario` when admin enabled.
- Admin enabled via `Settings(enable_admin=True)`, factory override `create_app(..., enable_admin=True)`, or `OPENCODE_MOCK_ENABLE_ADMIN=true`; disabled by default and route not registered.
- Delays configurable via `Settings` / env: `OPENCODE_MOCK_SUCCESS_DELAY` (0.05), `OPENCODE_MOCK_FAILURE_DELAY` (0.05), `OPENCODE_MOCK_SLOW_DELAY` (1.0).

## Tests

Executed in `projects/opencode-mock`:

- `uv sync` -> resolved 26 packages, installed project and dev deps successfully.
- `uv run pytest -q` -> `30 passed in 4.33s` (fresh run after final changes; loopback Uvicorn SSE tests included).
- `uv run ruff check .` -> `All checks passed!`.
- `uv run ruff format --check .` -> `16 files already formatted`.
- Uvicorn smoke test on loopback port 4107: `GET /api/info` returned version `2.6.7`/pid/urls/paths; `POST /api/session` returned `{"data": {... "id":"ses_1"...}}`; SSE returned initial `server.connected` frame with `id: evt_2`, `event: server.connected`, JSON data; process terminated cleanly ("server stopped cleanly").

Coverage includes: server info, session create/get/idempotency/child inheritance, validation/errors, message filtering/order/limit, prompt validation/idempotency/conflicts/busy, acceptance-vs-completion, success/failure/slow/never_complete, interrupt idle/active/cancellation, shutdown cleanup, concurrent sessions, admin disabled/enabled, env settings, SSE wire format/schema fields/filtering/multiple subscribers/interruption/concurrent sessions.

## Blockers

None.

## Interface Proposals

None required. `INTERFACES.md` remains for main agent to update.

## Spec Ambiguities / Known Limitations

- `session.idle` schema has no `durable` property in 2.6.7; emitted without `durable` per schema. `server.connected` also has no `created`/`durable` properties.
- `resume=false` stores the inbox item and returns it without starting execution; pending inbox items are not auto-delivered by later prompts.
- Prompt attachments are validated at top-level/nested schema shapes but not materialized into message/inbox `Prompt.FileAttachment` payloads.
- Message pagination cursors are always `null`; incoming non-null cursors return `InvalidCursorError`.
- No authentication is implemented; Basic Auth headers are ignored.
- SSE streams are volatile (no replay/history) and no heartbeat frames are sent.
- Shutdown cancels active executions without emitting terminal events.
- No persistence; restart discards all state.

## Handoff Checklist

- [x] Endpoint subset documented.
- [x] Request and response schemas verified against 2.6.7 contract.
- [x] Mock implementation completed.
- [x] SSE behavior validated.
- [x] Interruption validated.
- [x] All required tests passing.
- [x] Known limitations documented.
- [x] Main agent notified via this status for review (seek acceptance).

## Follow-up

- Added `projects/opencode-mock/.gitignore` after main-agent acceptance to ignore local venv, Python caches, and SQLite artifacts, consistent with `projects/telegram-bot/.gitignore`.
