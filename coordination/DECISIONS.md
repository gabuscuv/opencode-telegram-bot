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
