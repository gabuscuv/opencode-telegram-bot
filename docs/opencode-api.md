# OpenCode API

## Authoritative Contract

The integration targets **OpenCode 2.6.7**. The authoritative OpenAPI specification is:

```text
contracts/opencode/2.6.7/openapi.json
```

All implemented mock endpoints, supervisor client requests, event schemas, and response parsing follow this specification. Endpoint paths, wrappers, error `_tag` shapes, and SSE payloads were verified against the actual contract rather than assumed from other versions.

## Implemented Subset

Both the mock and the supervisor HTTP client implement only the operations required by the supervisor:

| Operation | Method and path |
|---|---|
| Server information | `GET /api/info` |
| List sessions | `GET /api/session` |
| List active sessions | `GET /api/session/active` |
| Create session | `POST /api/session` |
| Get session | `GET /api/session/{sessionID}` |
| List session messages | `GET /api/session/{sessionID}/message` |
| Submit prompt | `POST /api/session/{sessionID}/prompt` |
| Interrupt session execution | `POST /api/session/{sessionID}/interrupt` |
| Subscribe to execution events | `GET /api/event` (SSE) |

Key contract details:

- `GET /api/info` and `POST /api/session/{sessionID}/interrupt` return their objects directly.
- Session, session-list, message-list, and prompt responses wrap payloads in `{"data": ...}`; list responses also include `cursor: {"previous": ..., "next": ...}`.
- `GET /api/session` supports `limit`, `order` (`asc`/`desc`), `search`, `parentID`, `archived`, `directory`, `project`, `subpath`, and cursor parameters. The supervisor uses `limit`/`order` for recent sessions; pagination cursors remain a documented client capability, while the mock returns null cursors and rejects incoming cursor values.
- `GET /api/session/{sessionID}/message` supports `limit`, `order`, `type`, and cursor query parameters. The supervisor requests recent messages with `order=desc&limit=N` and reverses them for chronological display.
- Assistant message `content` is a union of `text`, `reasoning`, and `tool` blocks in 2.6.7. Tool blocks carry a status-dependent state (`streaming`, `running`, `completed`, `error`) and output content blocks (`text` or `file`). The client preserves unknown content-block types and unknown session-message variants as diagnostics rather than failing the whole response; malformed required fields raise `OpenCodeProtocolError` with field locations.
- **Session activity:** `Session.Info.outcome` is an optional terminal outcome (`succeeded`/`failed`/`interrupted`) of an execution, not a live status field; timestamps are informational and cannot prove completion. `GET /api/session/active` returns `{"data": {"ses_...": {"type": "running"}}}` for sessions whose agent is running right now; absent sessions are idle. The supervisor resolves explicit states `RUNNING`, `IDLE`, `COMPLETED`, `INTERRUPTED`, `FAILED`, `UNKNOWN` (`session_state.py`). If active-session lookup fails/unavailable, state is `UNKNOWN` while any recorded outcome is preserved separately; missing metadata is never treated as finished.
- Session IDs start with `ses`, message IDs with `msg_`, and event IDs with `evt_`.
- Errors use encoded shapes such as `InvalidRequestError`, `SessionNotFoundError`, `ConflictError`, and `InvalidCursorError` (`_tag` plus fields).
- SSE frames carry `id`, `event`, and JSON-encoded `V2Event` data. `GET /api/event` is a global stream across all server locations; the contract exposes an optional `types` filter (single event enum or repeated array values). Live OpenCode 2.6.7 rejected comma-joined strings like `types=session.created,session.execution.started`/`types` with HTTP 400 `InvalidRequestError`. The Supervisor client and monitor now request the complete unfiltered stream (`GET /api/event` with no query; any legacy `types` argument is ignored and logged at DEBUG) and perform allowlist filtering locally. A rejected filter validation body is preserved in sanitized HTTP error diagnostics/excerpts. Lifecycle completion events are `session.execution.succeeded`, `session.execution.failed`, and `session.execution.interrupted` (plus `session.idle` after terminal outcomes). There is no `session.updated` in 2.6.7; equivalent metadata events include `session.renamed` and `session.metadata.updated`. `session.created` data includes `sessionID`, OpenCode `projectID`, `location`, and optional `title`; execution events include `sessionID` (durable `aggregateID` also carries session ID) and failure/error or interruption reason where applicable. Event metadata has no Supervisor project ID; the monitor associates events by the configured OpenCode instance whose stream emitted them. Streams are volatile with no replay.
- The independent `SessionEventMonitor` subscribes per configured project instance (one global stream per configured OpenCode server), establishes a silent startup baseline from session-list/active-session APIs, reconciles reconnects, and emits proactive notifications only for external/origin-unknown sessions. Supervisor-managed sessions are suppressed to avoid duplicate task notifications. Dedup keys are persisted in SQLite (`processed_notifications`).
- Prompt submission acceptance is distinct from execution completion. The supervisor monitors events and reconciles through session/message retrieval after disconnects. Successful completion reports prioritize the final assistant text and extract available files, commands/tests, warnings, and incomplete-summary notes; a retrieval/parse failure never changes a succeeded task into a failed task.

The full validated contract details and payload examples are maintained in `coordination/INTERFACES.md`.

## Mock-Only Behavior

- Deterministic scenarios: `success`, `failure`, `slow`, `never_complete`.
- Scenario control is available through `POST /_mock/scenario` only when explicitly enabled for development/testing (`OPENCODE_MOCK_ENABLE_ADMIN=true`, disabled by default). It is not part of the OpenCode API and is never used by production supervisor code.
- State is in memory and deterministic; the mock does not implement authentication, SSE replay, persistence, or unrelated OpenCode endpoints.
- The mock emits `user`, `assistant`, and `idle` message variants for generated scenarios and supports session listing/filtering plus message `type`/`order`/`limit`; full real-server content-block and message variants are accepted by the supervisor client models and covered with contract fixtures in tests.

## Client Behavior

`HttpOpenCodeClient` supports configurable base URLs, optional HTTP Basic Auth when both username and password are configured, request timeouts, explicit connection/HTTP/protocol errors with rich secret-safe diagnostics (project, redacted instance URL, method/endpoint, category/cause, timeout, retry status, response excerpt), SSE parsing/filtering, clean stream closure, and no automatic prompt retry. Credentials and sensitive query parameters are never included in logs, exception messages, or Telegram output.

The Telegram layer validates every rendered HTML chunk against the supported Bot API HTML subset before sending. Unexpected handler exceptions are caught by the application error handler, logged with a sanitized traceback and update/user/chat/command context, and answered with a safe fallback message so polling continues. HTTP client logging is protected by a pre-emission `RedactingLogFilter` on `httpx`/`httpcore`/`telegram` loggers and root handlers: Telegram bot tokens in `/bot<token>/...` URLs, sensitive query values, authorization headers, configured secrets, and tracebacks are redacted, while sanitized method/path/status/duration diagnostics remain available at `DEBUG`.

See `projects/telegram-bot/README.md` and `projects/opencode-mock/README.md` for project-specific commands and settings.
