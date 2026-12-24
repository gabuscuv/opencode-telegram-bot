# Shared Interfaces

## Authority

- External API contract: `contracts/opencode/2.6.7/openapi.json` (OpenCode **2.6.7**).
- Accepted implementation contract for the repository mock: `projects/opencode-mock/**` and its tests.
- This document records the validated subset that the Telegram supervisor may rely on.

## OpenCode HTTP Subset Accepted

Base URL is configurable per project (for the local mock: `http://127.0.0.1:4096`). All JSON responses are `application/json` unless noted.

| Operation | Method and path | Success response |
|---|---|---|
| Server info | `GET /api/info` | `ServerInfo` directly (no wrapper): required `version`, `pid`, `urls`, `paths: {tmp}`; optional `hostname`, `capabilities` |
| Active sessions | `GET /api/session/active` | `200 {"data": {"ses_...": {"type": "running"}}}` for sessions currently executing; absent sessions are idle |
| List sessions | `GET /api/session` | `200 {"data": [Session.Info...], "cursor": {"previous": null, "next": null}}`; query `limit`, `order`, `search`, `parentID`, `archived`, `directory`, `project`, `subpath`, `cursor` |
| Create session | `POST /api/session` | `200 {"data": Session.Info}` |
| Get session | `GET /api/session/{sessionID}` | `200 {"data": Session.Info}` |
| List messages | `GET /api/session/{sessionID}/message` | `200 {"data": [Session.Message.Info...], "cursor": {"previous": null, "next": null}}`; query `limit`, `order`, `type`, `cursor` |
| Submit prompt | `POST /api/session/{sessionID}/prompt` | `200 {"data": Session.Inbox.User}` |
| Interrupt session | `POST /api/session/{sessionID}/interrupt` (optional `resume=true\|false`) | `200 {"interrupted": bool}` directly (no wrapper) |
| Subscribe events | `GET /api/event` (global across server locations; optional `types`) | `text/event-stream`; volatile (no replay). Supervisor requests the complete stream with no query and filters locally. |

### Identifiers

- `Session.ID`: string matching `^ses`
- `Session.Message.ID`: string matching `^msg_`
- `Event.ID`: string matching `^evt_`
- Mock generates deterministic IDs: sessions `ses_N`, messages `msg_N`, events `evt_N`, streams `stream_N`.

### Request bodies accepted by the mock

`POST /api/session` (strict, no extra properties):

```json
{
  "id": "ses_optional",
  "parentID": "ses_optional",
  "title": "optional",
  "agent": "optional",
  "model": {"id": "m", "providerID": "p", "variant": "optional"},
  "location": {"directory": "/abs/path"},
  "metadata": {},
  "permissions": [{"action": "read", "resource": "*", "effect": "allow"}]
}
```

All fields are optional. Reusing an existing `id` returns the existing session unchanged.

`POST /api/session/{sessionID}/prompt` (strict, no extra properties):

```json
{
  "id": "msg_optional",
  "text": "required prompt text",
  "files": [],
  "agents": [],
  "skills": [],
  "metadata": {},
  "delivery": "steer | queue",
  "resume": true
}
```

Reusing the same prompt `id` in the same session returns the original `Session.Inbox.User`; reusing it across sessions/items returns `409 ConflictError`. A second prompt while the same session is actively executing returns `409 ConflictError` (mock limitation; supervisor must serialize per project).

### Response payload essentials

`Session.Info` (required fields shown; optional fields omitted when null; optional timestamps `created`/`updated` may be absent and must not imply completion):

```json
{
  "id": "ses_1",
  "projectID": "mock_project",
  "cost": 0.0,
  "tokens": {
    "input": 0.0,
    "output": 0.0,
    "reasoning": 0.0,
    "cache": {"read": 0.0, "write": 0.0}
  },
  "time": {"created": 0.0, "updated": 0.0},
  "location": {"directory": "/tmp/opencode-mock"},
  "parentID": "ses_optional",
  "agent": "optional",
  "model": {"id": "m", "providerID": "p"},
  "outcome": "succeeded | failed | interrupted",
  "title": "optional",
  "metadata": {},
  "permissions": []
}
```

Activity semantics: `outcome` is a recorded terminal outcome only, not a current-running status. `GET /api/session/active` is authoritative for active executions; sessions missing from it are idle. The supervisor maps this to `RUNNING`, `IDLE`, `COMPLETED`, `INTERRUPTED`, `FAILED`, or `UNKNOWN`; `UNKNOWN` is used when active-session status cannot be retrieved or outcome is unrecognized and is never collapsed into `COMPLETED`.

`Session.Inbox.User` (prompt acceptance response; acceptance is not completion):

```json
{
  "id": "msg_1",
  "sessionID": "ses_1",
  "time": {"created": 0.0},
  "type": "user",
  "payload": {"text": "prompt", "metadata": {}},
  "delivery": "steer"
}
```

`Session.Message.Info` variants returned by message listing:

- `user`: `{"id", "time": {"created"}, "text", "type": "user"}` plus optional `metadata`, `files`, `agents`, `skills`
- `assistant`: `{"id", "time": {"created", ...}, "type": "assistant", "agent", "model", "content": [Assistant.ContentPart...]}` plus optional `finish`, `metadata`, `error`, etc. `Assistant.ContentPart` in 2.6.7 is a union of:
  - text: `{"type": "text", "text": "..."}`
  - reasoning: `{"type": "reasoning", "text": "..."}` plus optional timing/native
  - tool: `{"type": "tool", "id", "name", "state": {...}}` where `state.status` is `streaming|running|completed|error`, with `input`, optional `metadata`, `content: [{"type": "text", "text"} | {"type": "file", "uri", "mime", "name"?}]`, and optional structured `error`
- `idle`: `{"id", "time": {"created"}, "type": "idle", "outcome": "succeeded|failed|interrupted"}` plus optional `error` (`Session.StructuredError`: `{"type", "message"}`)
- Additional contract message variants modeled by the supervisor client: `system`, `synthetic`, `skill`, `shell`, `compaction`, `agent-switched`, `model-switched`, `location-switched`; unknown variants/content blocks are preserved as unsupported markers with warnings rather than failing the whole session response.

Session list ordering is by session update time (`order=desc` newest first by default in the mock; supervisor requests `order=desc`). Message list `order=desc` returns newest first; the supervisor reverses results for chronological display. Pagination cursors remain `null` in the mock and incoming cursor values return `InvalidCursorError`.

### Error responses

HTTP errors use the OpenAPI encoded `_tag` shapes (JSON):

- `400 InvalidRequestError`: `{"_tag": "InvalidRequestError", "message": "...", "kind": "...", "field": "..."}` (optional fields omitted)
- `400 InvalidCursorError`: `{"_tag": "InvalidCursorError", "message": "..."}`
- `401 UnauthorizedError` when auth is enabled on a real server: `{"_tag": "UnauthorizedError", "message": "..."}`
- `404 SessionNotFoundError`: `{"_tag": "SessionNotFoundError", "sessionID": "ses_...", "message": "..."}`
- `409 ConflictError`: `{"_tag": "ConflictError", "message": "...", "resource": "optional"}`

Invalid session ID patterns in paths return `400 InvalidRequestError`; valid but unknown IDs return `404 SessionNotFoundError`. The mock maps FastAPI validation failures to `400`, not `422`.

## SSE and Event Contract

`GET /api/event` returns `text/event-stream`. Each SSE frame contains:

```text
id: evt_N
event: <event type>
data: <JSON-encoded V2Event object>
```

The initial frame on every connection is `server.connected`:

```json
{"id": "evt_N", "type": "server.connected", "data": {"stream": "stream_N"}}
```

Lifecycle events emitted by the mock (all include `id`, `created`, `type`, `data`; durable events include `durable: {"aggregateID": "ses_N", "seq": 0, "version": 1}` and `location: {"directory": "/..."}`):

| Event type | Durable | `data` payload |
|---|---|---|
| `session.created` | yes | `sessionID`, `projectID`, `location`, `slug`, `version` (plus optional session fields) |
| `session.inbox.enqueued` | yes | `sessionID`, `inboxID`, `item: {type: "user", payload, delivery}` |
| `session.inbox.delivered` | yes | `sessionID`, `inboxID` |
| `session.execution.started` | yes | `sessionID` |
| `session.execution.succeeded` | yes | `sessionID` |
| `session.execution.failed` | yes | `sessionID`, `error: {type, message}` |
| `session.execution.interrupted` | yes | `sessionID`, `reason: "user"` |
| `session.idle` | no | `sessionID` |

Delivery semantics:

- The mock broadcasts live events to all connected SSE subscribers for all sessions; there is no replay/history.
- Supervisor should connect the stream before creating/prompting, filter or dispatch by event `type`, and associate events with tasks via `data.sessionID`.
- `session.execution.succeeded` / `session.execution.failed` / `session.execution.interrupted` (and/or `session.idle` plus message/session outcome retrieval) are the lifecycle completion signals. HTTP `200` from prompt submission only means accepted.
- After stream disconnects, reconnect and reconcile via `GET /api/session/{sessionID}` (`outcome`) and `GET /api/session/{sessionID}/message` (idle message outcome).

## Mock-Only Administration (Not OpenCode Contract)

- `POST /_mock/scenario` with `{"scenario": "success|failure|slow|never_complete"}` or `{"scenario": "...", "session_id": "ses_..."}` sets default/per-session deterministic scenario.
- Disabled by default; only registered when `OPENCODE_MOCK_ENABLE_ADMIN=true` or app factory enables admin for tests. Never expose publicly.
- Not used by production supervisor code; tests may enable it to select scenarios.

## Internal Supervisor Client Boundary

The supervisor's OpenCode client remains independent of FastAPI and Telegram and exposes domain-level operations: server info, list/create/get session, submit prompt, list messages, interrupt, and event stream subscription. It supports configurable base URLs, HTTP Basic Auth, timeouts, and explicit communication errors; credentials are never logged. Session operations are scoped to the selected project's client. Supervisor task records are only created for Telegram-requested tasks, never for externally created OpenCode sessions.

Proactive notification monitoring is a separate service (`session_monitor.py`) with its own SSE subscriptions and `NotificationStateStore`; it consumes `session.created`, `session.execution.started/succeeded/failed/interrupted`, and `session.idle`, suppresses supervisor-managed sessions, baselines existing sessions at startup, persists dedup keys in `processed_notifications`, and never interferes with task dispatch/monitoring.

## Known Accepted Mock Limitations

- One active execution per session; busy prompts return `409`.
- Prompt attachments are schema-validated but not materialized in stored messages.
- `resume: false` accepts an inbox item without starting execution; pending items are not auto-delivered later.
- Message pagination cursors are null; incoming cursors rejected.
- No mock authentication, no SSE replay/heartbeat, no persistence; shutdown cancels active executions without terminal events.
