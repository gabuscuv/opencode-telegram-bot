# OpenCode Supervisor

A lightweight, self-hosted supervisor for managing multiple [OpenCode](https://opencode.ai/) instances through Telegram.

The goal is to provide a centralized interface for submitting development tasks, monitoring their execution, and receiving results from independently running OpenCode environments.

## Overview

The system consists of two independent Python projects:

| Project | Description |
|---|---|
| `telegram-bot` | Telegram interface and supervisor responsible for task dispatching, execution monitoring, and reporting. |
| `opencode-mock` | Lightweight mock of the OpenCode HTTP API for local development and automated testing. |

The supervisor communicates with existing OpenCode instances through their HTTP APIs. It does not manage their internal development environments.

## Architecture

```text
                    Telegram
                        |
                        v
              +-------------------+
              | Telegram Bot      |
              |                   |
              | Command Handling  |
              | Authorization     |
              +---------+---------+
                        |
                        v
              +-------------------+
              | Supervisor        |
              |                   |
              | Task Dispatcher   |
              | Per-project Queue |
              | Execution Monitor |
              +---------+---------+
                        |
             +----------+----------+
             |                     |
             v                     v
    +----------------+    +----------------+
    | OpenCode       |    | OpenCode       |
    | Blender        |    | .NET           |
    |                |    |                |
    | HTTP API       |    | HTTP API       |
    +----------------+    +----------------+

              +-------------------+
              | OpenCode Mock     |
              |                   |
              | Development and   |
              | Automated Testing |
              +-------------------+
```

The mock is a development/testing dependency, not a production component.

## Core Principles

- **User-controlled execution:** Only explicitly requested tasks are dispatched. The supervisor does not invent or autonomously initiate development work.
- **Independent projects:** Each OpenCode environment is configured and managed independently.
- **Concurrent execution:** Different projects may execute tasks simultaneously.
- **Per-project serialization:** At most one active task per OpenCode project. Additional tasks wait in that project's queue.
- **API-based integration:** Communication with OpenCode uses its HTTP API.
- **Isolation:** Existing OpenCode container security and workspace boundaries must be preserved.
- **Minimalism:** Implement only the functionality required for reliable task supervision.

## Repository Structure

```text
opencode-telegram-bot/
├── README.md
├── AGENTS.md
├── LICENSE
├── .gitignore
│
├── contracts/
│   └── opencode/
│       └── 2.6.7/
│           └── openapi.json
│
├── coordination/
│   ├── README.md
│   ├── STATUS.md
│   ├── DECISIONS.md
│   ├── INTERFACES.md
│   └── agents/
│       ├── mock.md
│       └── telegram.md
│
├── docs/
│   ├── architecture.md
│   ├── development.md
│   └── opencode-api.md
│
└── projects/
    ├── telegram-bot/
    │   ├── README.md
    │   ├── pyproject.toml
    │   ├── uv.lock
    │   ├── .env.example
    │   ├── .gitignore
    │   ├── src/
    │   │   └── telegram_supervisor/
    │   └── tests/
    │
    └── opencode-mock/
        ├── README.md
        ├── pyproject.toml
        ├── uv.lock
        ├── .gitignore
        ├── src/
        │   └── opencode_mock/
        └── tests/
```

## Technology Stack

| Component | Technology |
|---|---|
| Language | Python 3.12+ |
| Dependency management | uv |
| Telegram interface | python-telegram-bot |
| HTTP client | HTTPX |
| API mock | FastAPI + Uvicorn |
| Data validation | Pydantic |
| Persistence | SQLite |
| Testing | pytest + pytest-asyncio |
| Code quality | Ruff |

Each Python project maintains its own dependencies and development environment.

## OpenCode Integration

The supervisor targets OpenCode **2.6.7**.

The authoritative API specification is stored at:

```text
contracts/opencode/2.6.7/openapi.json
```

The integration is expected to use the documented HTTP API for:

- Server information and availability.
- Session listing, active-execution discovery, and retrieval, including sessions started outside Telegram.
- Prompt submission.
- Execution event monitoring.
- Session message retrieval (including pagination limits and mixed text/reasoning/tool content).
- Execution interruption.

Prompt acceptance must not be interpreted as task completion. The supervisor must monitor the actual execution lifecycle. Session metadata and message history are read from OpenCode on demand; the supervisor does not keep a separate session database.

## Development

Development should initially happen locally, independently of the existing OpenCode containers.

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- Git

### Telegram Supervisor

```bash
cd projects/telegram-bot

uv sync
uv run pytest
```

### OpenCode Mock

```bash
cd projects/opencode-mock

uv sync
uv run pytest
```

The mock will provide deterministic execution scenarios, allowing the supervisor to be tested without real OpenCode instances or LLM providers.

## Security Considerations

- Telegram access must be restricted to authorized users.
- OpenCode credentials must be externalized and never committed.
- The supervisor must not require Docker socket access.
- The supervisor must not receive direct access to project workspaces.
- Existing OpenCode container isolation must remain intact.
- Mock administrative endpoints must not be exposed in production.

## Project Status

<badge color="warning">Initial implementation validated locally</badge>

The OpenCode 2.6.7 API mock and the Telegram supervisor foundation/runtime are implemented and covered by automated tests:

1. OpenCode API mock implemented and validated against the 2.6.7 contract (34 tests passing; includes session listing and active-session state).
2. OpenCode HTTP/SSE client implemented and tested against the running mock, including mixed-content message parsing, session discovery/activity, duration diagnostics, and rich secret-safe communication diagnostics.
3. Per-project FIFO queues, task dispatching, execution monitoring, interruption, SQLite persistence, active-session reconciliation/recovery, and secret-redacting HTTP logging implemented; supervisor tests pass (live-mock integration tests gated and passing when the mock is running).
4. Telegram command handling (`/start`, `/help`, `/projects`, `/task`, `/status`, `/cancel`, `/sessions`, `/session`, `/history`), authorization, completion summaries/notifications, centralized validated HTML rendering, global error handling, and entry point implemented.
5. OpenCode 2.6.7 assistant content parsing, session activity semantics (`RUNNING`/`IDLE`/`COMPLETED`/`INTERRUPTED`/`FAILED`/`UNKNOWN`), session discovery/history inspection, project availability, error diagnostics, logging, and independent proactive SSE session monitoring with persistent dedup are unit- and mock-tested (proactive external/TUI notification behavior not yet verified against a live OpenCode instance).
6. Remaining validation: real Telegram bot operation and existing OpenCode instances (`opencode-blender`, `opencode-dotnet`). The Telegram bot token exposed in earlier production HTTP logs is compromised and must be rotated via BotFather.

See `docs/development.md`, `docs/opencode-api.md`, and `coordination/STATUS.md` for current details and known limitations.

## License

See [LICENSE](LICENSE).

