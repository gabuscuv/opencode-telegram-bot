# Architectural Decisions

## DEC-001 — Authoritative API version is 2.6.7

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** The implementation brief referenced `contracts/opencode/2.6.6/openapi.json`, but the repository contains only `contracts/opencode/2.6.7/openapi.json`, and `AGENTS.md`, `README.md`, and `docs/architecture.md` all identify 2.6.7 as authoritative.
- **Decision:** Use OpenCode 2.6.7 (`contracts/opencode/2.6.7/openapi.json`) for all mock and client work.
- **Consequences:** No 2.6.6 contract is present or used.

## DEC-002 — Minimal validated OpenCode endpoint subset

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** The supervisor only needs availability, sessions, prompts, messages, interruption, and execution events.
- **Decision:** Implement and rely on only: `GET /api/info`, `POST /api/session`, `GET /api/session/{sessionID}`, `GET /api/session/{sessionID}/message`, `POST /api/session/{sessionID}/prompt`, `POST /api/session/{sessionID}/interrupt`, `GET /api/event`.
- **Consequences:** Session list/delete/patch, fork, shell, permissions management, and other OpenCode routes are out of scope unless a concrete supervisor requirement appears.

## DEC-003 — Scenario selection via disabled-by-default mock admin endpoint

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** Deterministic test scenarios are required, but adding non-contract fields to OpenCode request bodies would violate the 2.6.7 schema (`additionalProperties: false`). Security requirements also require mock administrative endpoints to be disabled outside development/testing.
- **Decision:** Provide `POST /_mock/scenario` only when explicitly enabled (`OPENCODE_MOCK_ENABLE_ADMIN=true` or app factory/test setting). Default scenario is `success`. The production supervisor never calls this route.
- **Consequences:** Tests use the admin endpoint or app settings to choose `success`, `failure`, `slow`, or `never_complete`; mock wire payloads remain contract-compatible.

## DEC-004 — Subscribe-before-prompt and reconcile after disconnect

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** Mock SSE streams are live-only (no replay/history), and real OpenCode events may be missed if the connection drops.
- **Decision:** The supervisor must establish the event subscription before submitting a prompt and must reconcile state through session/message APIs when a stream disconnects/reconnects. Prompt HTTP acceptance is never treated as completion.
- **Consequences:** The supervisor must track the active execution's session ID and be able to determine terminal outcome from the session `outcome` and idle/assistant messages even without events.

## DEC-005 — Per-session single active execution in mock

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** The supervisor enforces at most one active task per project, so a second concurrent prompt on the same session is outside normal operation.
- **Decision:** Mock returns `409 ConflictError` for a prompt on a session with an active execution.
- **Consequences:** Supervisor queues must ensure only one active task per project and never dispatch a second prompt to an active session.

## DEC-006 — Telegram configuration via environment variables

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** Configuration must be external and secrets must not be committed or logged.
- **Decision:** Foundation uses `pydantic-settings` with `TELEGRAM_BOT_TOKEN` (`SecretStr`), `TELEGRAM_AUTHORIZED_USER_IDS` (comma-separated positive integers), and `OPENCODE_PROJECTS` (JSON array of project objects with validated IDs/base URLs/optional paired Basic Auth and timeouts). Safe summaries and validation formatting omit secret values.
- **Consequences:** Operators supply configuration through environment/secret mechanisms; tests construct settings explicitly without credentials.

## DEC-007 — Foundation before OpenCode integration

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** Coordination protocol requires a mock acceptance gate before supervisor HTTP integration.
- **Decision:** Telegram foundation (configuration, models/lifecycle, authorization, abstract client protocol, entry point) was implemented and tested independently first. Actual client integration and runtime features follow only after mock acceptance.
- **Consequences:** No guessed OpenCode requests/events existed prior to acceptance; accepted contract is now recorded in `coordination/INTERFACES.md`.

## DEC-008 — Initial supervisor runtime and Telegram command surface

- **Status:** Accepted for initial implementation; user confirmation recommended
- **Date:** 2026-12-23
- **Context:** The architecture requires user-controlled task submission, per-project queues, monitoring, interruption, persistence, and Telegram commands, but does not prescribe exact command names or notification routing details.
- **Decision:**
  - Commands are `/help`, `/projects`, `/task <project> <prompt>`, `/status <task_id>`, and `/cancel <task_id>`, all authorization-first.
  - Each task creates a new OpenCode session titled with the task ID; tasks are never auto-retried after prompt submission errors/timeouts.
  - Final assistant reply text and task errors are stored with the task for status/reporting/recovery (not full event histories or all message contents).
  - `request_interrupt`/`cancel_task` return after the interrupt request is processed; terminal `INTERRUPTED` is confirmed asynchronously by the monitor/reconciliation.
  - Unconfirmed persisted `DISPATCHING` tasks after restart are marked `FAILED` with an outcome-unknown error and are not redispatched.
  - Notifications are sent to the requester's Telegram user ID, assuming private chats where user ID equals chat ID.
- **Consequences / items for user confirmation:**
  - Review whether the command surface and private-chat notification assumption match intended deployment.
  - `default_model` and `execution_timeout_seconds` remain configured but not yet applied by dispatch/monitoring; applying them requires a concrete model/timeout policy decision.
  - Validation against live Telegram and existing real OpenCode environments remains required before production use.

## DEC-009 — Mixed assistant content, session inspection, and rich completion replies

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** Real OpenCode 2.6.7 assistant messages contain `reasoning` and `tool` content blocks in addition to `text`; restricting `content` to text caused `OpenCodeProtocolError` during successful completion retrieval. Users also need to inspect existing OpenCode sessions (including sessions created through the TUI) and receive useful completion summaries.
- **Decision:**
  - Model the 2.6.7 assistant content union (`text`, `reasoning`, `tool`) and documented message variants; preserve unknown content-block/message shapes as explicit unsupported markers with warnings, while continuing to reject malformed required fields with `OpenCodeProtocolError` field locations.
  - Extend the existing client with `GET /api/session` session discovery and query parameters for session/message listing; route all session operations through the selected project's client. OpenCode remains the source of truth; do not add a session database.
  - Add `/sessions`, `/session`, and `/history` commands with in-memory, user- and project-scoped numbered selections from the latest listing, plus full session IDs. Use configurable message limits and reverse descending API results for chronological display.
  - On successful task completion, prioritize the final assistant text for `Task.result` and store a derived `Task.completion_report` with files, commands/tests, warnings, and incomplete-summary notes (SQLite schema migrates with an added nullable column). If message retrieval/parsing fails, keep the task `SUCCEEDED` and notify with an explicit incomplete-summary note while logging diagnostics.
  - Improve `/start`, `/help`, `/projects`, `/status`, task acknowledgements, and terminal notifications; use Telegram HTML consistently, escape dynamic content, and split long replies under the Telegram message limit with tags rebalanced across chunks.
- **Consequences:**
  - Completion notifications are more detailed and resilient but do not persist full message histories.
  - Session inspection is read-only and does not create or modify Supervisor task records.
  - Inline-keyboard session callbacks and cursor-based history navigation are not implemented; numbered commands plus configurable limits provide the supported interaction.
  - Live validation against existing OpenCode instances and Telegram remains required.

## DEC-010 — Central Telegram HTML rendering and rich diagnostics

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** `/sessions blender` failed in deployment because literal usage text containing `<project>` bypassed HTML escaping, and Telegram rejected the malformed HTML. OpenCode/session/task errors also lacked enough context for container-log diagnosis, and unexpected Telegram handler errors were not handled globally.
- **Decision:**
  - Centralize Telegram rendering in `telegram_formatting.py`: escape all dynamic content, expose trusted formatting helpers (`bold`, `code`, `link`, etc.), validate every chunk against the supported Bot API HTML subset, and keep tags/entities atomic when splitting.
  - Fix static usage/footer markup to escape literal angle brackets and use centralized helpers across command renderers and notifications.
  - Add `diagnostics.py` for URL/query/secret redaction and user-facing error composition. OpenCode errors carry project, redacted instance URL, method/path, status/response excerpt, connection category/cause, timeout, retry status, and validation field/types without leaking credentials.
  - Record `Task.failure_stage` (with SQLite migration) and format stage-aware failure notifications with lifecycle facts, sanitized details, advice, and diagnostic reference; message-retrieval/notification-delivery failures never flip a succeeded OpenCode task to failed.
  - Register a global Telegram error handler that logs sanitized tracebacks with update/user/chat/command context and sends a safe fallback reply; validate notification failures and log them with task/project/session/chat context.
  - Add timestamped contextual logging configured by `SUPERVISOR_LOG_LEVEL` (default `INFO`).
- **Consequences:**
  - Every generated Telegram chunk is independently valid HTML; malformed output is caught and handled without stopping polling.
  - Diagnostics are more verbose in logs and user replies but avoid raw tracebacks, conversation dumps, tokens, passwords, and redacted URL query values.
  - Existing SQLite task metadata gains one nullable `failure_stage` column with backward-compatible initialization migration.

## DEC-011 — Session activity uses active-session endpoint; HTTP logs redact tokens

- **Status:** Accepted
- **Date:** 2026-12-23
- **Context:** `Session.Info` has no current-running field; `outcome` is an optional terminal outcome. Treating missing outcome/timestamps or message presence as finished/running caused incorrect activity detection and premature reconciliation. In addition, httpx INFO logs printed Telegram Bot API URLs containing the bot token.
- **Decision:**
  - Use `GET /api/session/active` as the authoritative source for current execution activity (`running` entries); missing sessions are idle. Resolve explicit `RUNNING`/`IDLE`/`COMPLETED`/`INTERRUPTED`/`FAILED`/`UNKNOWN` via `session_state.resolve_session_activity`; preserve recorded outcomes separately and report `UNKNOWN` when active state is unavailable/unrecognized.
  - Extend client/supervisor/mock with active-session endpoint support. `/sessions` and `/session` show state, origin, timestamps (or unknown), latest message (bounded retrieval), and distinguish Existence, Execution activity, Last recorded outcome, and Associated Supervisor task.
  - Reconciliation and restart recovery check active-session state; currently active sessions (including persisted `DISPATCHING` tasks) resume monitoring, unknown active state retries/holds non-terminal state, and historical idle messages cannot finalize an active session. Recovery only fails inactive sessions with no terminal outcome/idle confirmation.
  - Install pre-emission `RedactingLogFilter` on `httpx`, `httpcore`, `telegram`, and root handlers; redact `/bot<token>/` URL paths, authorization headers, sensitive query values, configured secrets, and tracebacks. Suppress routine HTTP INFO polling at default INFO; sanitized HTTP diagnostics remain at DEBUG with project/method/path/status/duration.
- **Consequences:**
  - External TUI activity is detectable only when `GET /api/session/active` is supported and reachable; otherwise displayed as `UNKNOWN`. Verified against the mock, not yet against a live OpenCode instance.
  - The previously leaked Telegram bot token must be rotated via BotFather and production secrets updated.
  - `/sessions` performs one bounded latest-message request per listed session (max 5 concurrent).

## DEC-012 — Proactive notifications for external OpenCode session activity

- **Status:** Accepted
- **Date:** 2026-12-24
- **Context:** TUI/external sessions were only visible through manual `/sessions` commands. OpenCode 2.6.7 exposes a global volatile `GET /api/event` SSE stream with `session.created`, `session.execution.started/succeeded/failed/interrupted`, and `session.idle`; there is no `session.updated` event. Event data lacks a Supervisor project ID (session.created has OpenCode projectID/location; other events carry sessionID/durable aggregateID), and origin cannot reliably prove TUI versus another external client.
- **Decision:**
  - Add independent `SessionEventMonitor` subscribed once per configured OpenCode instance to `/api/event` filtered to lifecycle types, separate from Supervisor task event streams/dispatch.
  - Establish a silent initial baseline from session-list/active-session APIs; suppress historical notifications at startup. On reconnect use bounded exponential backoff with jitter and reconcile new/active/disappeared sessions where possible.
  - Notify all authorized Telegram users for external `session.created`, `execution.started`, and completion outcomes using centralized HTML formatting; classify origin as `Supervisor-managed` (task association or title convention) or `External / origin unknown`, never claiming TUI without evidence. Suppress supervisor-managed sessions to avoid duplicate task notifications.
  - Persist dedup claims in SQLite `processed_notifications` via `NotificationStateStore`; live events use event IDs, creation uses semantic session key; callback/Telegram failures log and never stop monitoring.
  - Add `SUPERVISOR_PROACTIVE_SESSION_NOTIFICATIONS` (default `true`) and wire monitor lifecycle into Telegram `post_init`/`post_shutdown`.
- **Consequences:**
  - Proactive delivery verified against the mock SSE stream and fake clients only; live OpenCode 2.6.7 validation remains pending. Stream volatility can miss intermediate events; reconnect reconciliation is best-effort. Same-server duplicate configured projects would duplicate event association/notifications; event origin remains origin-unknown for external clients.

## DEC-013 — Unfiltered SSE subscription for proactive monitoring

- **Status:** Accepted
- **Date:** 2026-12-24
- **Context:** Live OpenCode 2.6.7 returned HTTP 400 `InvalidRequestError` for the monitor's `GET /api/event?types=session.created,session.execution.started,...` request. The 2.6.7 contract schema allows a single enum string or an array, while the client serialized multiple values as one comma-joined string; the mock permissively accepted comma-separated values, hiding the mismatch.
- **Decision:**
  - Request the complete unfiltered `GET /api/event` stream (`Accept: text/event-stream`, no query parameters). Keep `types` as an ignored compatibility argument and log filter-ignore at DEBUG.
  - Filter an explicit local allowlist (`session.created`, `session.execution.started/succeeded/failed/interrupted`, `session.idle`), treat `server.connected` as a connection event, ignore unrelated types at DEBUG, and validate relevant event payloads per schema without terminating the stream on malformed events.
  - Preserve sanitized HTTP error response details (including rejected filter values when safe) in diagnostics.
  - Add regression/parsing tests for unfiltered subscriptions, query absence, chunk-split/multi-event SSE frames, malformed events, and diagnostics; extend mock/live-mock integration coverage.
- **Consequences:**
  - Monitor receives all event types from OpenCode and filters locally; increased event volume is accepted for protocol compatibility.
  - Live OpenCode 2.6.7 SSE verification remains required in the deployment environment (both `opencode-blender` and `opencode-dotnet`).

## DEC-014 — Inline session actions and concise completion notifications

- **Status:** Accepted
- **Date:** 2026-12-24
- **Context:** Proactive session notifications embedded manual `/session` text and could grow verbose if assistant content included reasoning, tools, shell commands, or code blocks. Users need one-tap inspection without changing SSE monitoring architecture.
- **Decision:**
  - Add `telegram_callbacks.py` with `SessionCallbackCodec` (direct ASCII callback data when <=64 bytes, hashed in-memory token fallback for long/Unicode IDs) and inline buttons `Inspect session` and `Recent history`.
  - Register `CallbackQueryHandler`; always answer callback queries, validate authorization/callback format/project/session, reuse existing `/session` and `/history` service paths for resolved IDs, and send a separate HTML-validated response. History is fetched only on explicit button press.
  - Completion notifications remain metadata/outcome only by default. When `SUPERVISOR_NOTIFICATION_INCLUDE_SUMMARY=true`, include only the final assistant text (never earlier assistant messages, reasoning, tool blocks/output, shell commands, or fenced code blocks), truncated to `SUPERVISOR_NOTIFICATION_SUMMARY_MAX_CHARS` (default 500). Missing/empty text yields the minimal outcome notification with action buttons.
- **Consequences:**
  - Tokenized fallback buttons expire after a bot restart (friendly error); typical direct callbacks remain stateless. Completion notifications are concise by default and optional summaries remain bounded and stripped of code blocks. Live Telegram delivery verification still depends on production bot credentials.
