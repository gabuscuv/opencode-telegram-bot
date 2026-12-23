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
| Create session | `POST /api/session` |
| Get session | `GET /api/session/{sessionID}` |
| List session messages | `GET /api/session/{sessionID}/message` |
| Submit prompt | `POST /api/session/{sessionID}/prompt` |
| Interrupt session execution | `POST /api/session/{sessionID}/interrupt` |
| Subscribe to execution events | `GET /api/event` (SSE) |

Key contract details:

- `GET /api/info` and `POST /api/session/{sessionID}/interrupt` return their objects directly.
- Session, message-list, and prompt responses wrap payloads in `{"data": ...}`.
- Session IDs start with `ses`, message IDs with `msg_`, and event IDs with `evt_`.
- Errors use encoded shapes such as `InvalidRequestError`, `SessionNotFoundError`, `ConflictError`, and `InvalidCursorError` (`_tag` plus fields).
- SSE frames carry `id`, `event`, and JSON-encoded `V2Event` data. Lifecycle completion events are `session.execution.succeeded`, `session.execution.failed`, and `session.execution.interrupted` (plus `session.idle` after terminal outcomes).
- Prompt submission acceptance is distinct from execution completion. The supervisor monitors events and reconciles through session/message retrieval after disconnects.

The full validated contract details and payload examples are maintained in `coordination/INTERFACES.md`.

## Mock-Only Behavior

- Deterministic scenarios: `success`, `failure`, `slow`, `never_complete`.
- Scenario control is available through `POST /_mock/scenario` only when explicitly enabled for development/testing (`OPENCODE_MOCK_ENABLE_ADMIN=true`, disabled by default). It is not part of the OpenCode API and is never used by production supervisor code.
- State is in memory and deterministic; the mock does not implement authentication, SSE replay, persistence, or unrelated OpenCode endpoints.
- The mock emits `user`, `assistant`, and `idle` message variants; the supervisor client's message model matches that accepted subset. Broader real-server message variants may require extension during live OpenCode validation.

## Client Behavior

`HttpOpenCodeClient` supports configurable base URLs, optional HTTP Basic Auth when both username and password are configured, request timeouts, explicit connection/HTTP/protocol errors, SSE parsing/filtering, clean stream closure, and no automatic prompt retry. Credentials are never included in logs, exception messages, or Telegram output.

See `projects/telegram-bot/README.md` and `projects/opencode-mock/README.md` for project-specific commands and settings.
