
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

## Supported Functionality

The initial implementation should cover the following operations, subject to the actual API contract:

| Operation | Purpose |
|---|---|
| Server information | Identify the mock server and its version |
| Session creation | Create independent sessions |
| Session retrieval | Retrieve session metadata |
| Session messages | Retrieve generated messages |
| Prompt submission | Accept a user prompt |
| Event stream | Publish execution lifecycle events |
| Interruption | Stop an active execution |

The mock must preserve the distinction between prompt acceptance and execution completion.

## Execution Scenarios

The mock should provide deterministic scenarios for testing:

| Scenario | Expected behavior |
|---|---|
| `success` | Execution completes successfully |
| `failure` | Execution terminates with an error |
| `slow` | Execution takes longer than usual |
| `never_complete` | Execution remains active until interrupted |

Scenario selection should be controllable during development and testing without requiring changes to production API behavior.

## Event Simulation

The mock must provide the event behavior required by the supervisor.

This includes relevant lifecycle transitions such as:

- Execution started.
- Execution succeeded.
- Execution failed.
- Execution interrupted.
- Text or message updates, when required by the integration.

Event names and payload structures must match the OpenCode 2.6.7 specification.

The event stream should support multiple independent sessions.

## State Management

The initial implementation should use in-memory state.

Requirements:

- Independent sessions.
- Deterministic session identifiers.
- Predictable execution transitions.
- Safe handling of concurrent requests.
- No persistent database.

Restarting the mock may discard all session state.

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

Run tests:

```bash
uv run pytest
```

Run linting:

```bash
uv run ruff check .
```

Format code:

```bash
uv run ruff format .
```

## Testing

Tests must verify:

- API request and response compatibility.
- Session creation and retrieval.
- Prompt acceptance.
- Asynchronous execution.
- Successful execution.
- Failed execution.
- Slow execution.
- Non-completing execution.
- Event delivery.
- Execution interruption.
- Multiple independent sessions.
- Invalid session identifiers.
- Authentication behavior, if enabled.

Tests must not depend on external services or real LLM providers.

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

