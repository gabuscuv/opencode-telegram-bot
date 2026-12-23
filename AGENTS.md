# AGENTS.md

## Project Overview

This repository contains a lightweight Python-based system for supervising multiple OpenCode instances.

The repository currently contains two independent projects:

- **`projects/telegram-bot`** — Telegram-based interface and supervisor responsible for receiving user commands, dispatching tasks, monitoring execution, and reporting results.
- **`projects/opencode-mock`** — Minimal mock implementation of the OpenCode HTTP API, used to develop and test the supervisor without requiring running OpenCode instances.

The supervisor is intended to control existing OpenCode environments. It must not replace, rebuild, or manage their internal development environments.

## General Engineering Principles

1. Prefer simple, maintainable solutions over unnecessary abstractions.
2. Keep responsibilities clearly separated.
3. Avoid implementing functionality that is not required by the current task.
4. Prefer asynchronous I/O for network communication and concurrent operations.
5. Use type hints and explicit data models.
6. Handle errors explicitly. Do not silently ignore failures.
7. Keep configuration external to application code.
8. Avoid unnecessary dependencies.
9. Write tests for important behavior and regression-prone functionality.
10. Do not introduce speculative features or future-proofing without a concrete requirement.

## Repository Boundaries

### Telegram Supervisor

Location: `projects/telegram-bot`

This project owns:

- Telegram command handling.
- User authorization.
- Task submission and dispatch.
- Per-project execution queues.
- OpenCode API communication.
- Execution monitoring and result reporting.
- Supervisor configuration.
- Task and session metadata persistence.

The supervisor must only execute work explicitly requested by the user.

It must not independently invent tasks, initiate development work, or modify project requirements.

Multiple configured OpenCode projects may execute simultaneously, but each project must have at most one active task at a time. Additional tasks should wait in that project's queue.

### OpenCode API Mock

Location: `projects/opencode-mock`

This project provides a lightweight, deterministic mock of the OpenCode HTTP API.

Its purpose is to support development and automated testing of the Telegram supervisor.

It must:

- Implement only API endpoints required by the supervisor.
- Follow the supplied OpenCode API specification.
- Simulate asynchronous session execution.
- Provide deterministic success, failure, slow, and non-completing scenarios.
- Support interruption of active executions.
- Provide the event stream behavior required by the supervisor.
- Keep state in memory.
- Avoid real LLM calls and external service dependencies.

It must not implement Telegram functionality, task scheduling, supervisor logic, persistent databases, or actual development-environment simulation.

## OpenCode API Contract

The authoritative API contract is:

`contracts/opencode/2.6.7/openapi.json`

The target OpenCode version is **2.6.7**.

When implementing API communication or mock endpoints:

1. Inspect the supplied specification before assuming endpoint paths, request parameters, response structures, or event payloads.
2. Use the actual API contract rather than relying on outdated examples or assumptions.
3. Do not invent endpoints or event types.
4. Preserve compatibility with the documented API.
5. If the specification does not provide enough information, identify the gap instead of silently inventing behavior.

The mock should implement only the subset required by the supervisor, not the entire OpenCode API.

## OpenCode Integration

The supervisor communicates with OpenCode through its HTTP API.

Configured instances may include:

- `opencode-blender`
- `opencode-dotnet`

These are existing, independently maintained environments.

Integration requirements:

- Use configurable base URLs.
- Support HTTP Basic Authentication when configured.
- Never hardcode credentials or expose secrets in logs.
- Apply reasonable connection and request timeouts.
- Handle connection failures and unavailable instances.
- Treat prompt submission acceptance separately from actual execution completion.
- Use the documented event stream and session APIs to determine execution status.
- Handle interruptions and unexpected session failures.

Do not assume that a successful prompt HTTP response means the task has completed.

## Security

Security and isolation are important design constraints.

- Never expose OpenCode credentials in Telegram messages or logs.
- Restrict bot access to explicitly authorized Telegram users.
- Validate incoming commands and configuration.
- Do not mount the Docker socket into the supervisor.
- Do not give the supervisor direct access to project workspaces.
- Do not weaken existing OpenCode container isolation.
- Do not expose internal control endpoints publicly.
- Keep mock-only administrative endpoints disabled outside development and testing.

## Python Development

Use:

- Python 3.12 or newer.
- `uv` for dependency and environment management.
- Type hints throughout application code.
- `pytest` for automated testing.
- `pytest-asyncio` for asynchronous tests.
- Ruff for formatting and linting.

Prefer project-local dependencies and independent `pyproject.toml` files.

Do not introduce a shared Python package or monorepo build system unless a concrete requirement justifies it.

## Testing

Tests should be deterministic and independent of real OpenCode instances.

For the supervisor:

- Mock HTTP interactions.
- Test command handling and authorization.
- Test task dispatch and per-project concurrency.
- Test queue behavior.
- Test execution monitoring.
- Test failure and interruption handling.

For the mock:

- Test API request and response contracts.
- Test session creation and retrieval.
- Test prompt execution scenarios.
- Test event delivery.
- Test interruption.
- Test independent concurrent sessions.

Do not require external network access or real LLM providers to run the test suite.

## Documentation

Keep documentation concise and accurate.

Update documentation when changing:

- Project responsibilities.
- Configuration options.
- API behavior.
- Development commands.
- Deployment assumptions.

Do not document unimplemented functionality as if it already exists.

## AI attribution

Every commit containing AI-assisted work ends with trailers, after a blank line:

    Assisted-by: OpenCode:<model-id> [analysis-tool]

    | Trailer | Use | Who adds it |
    | --- | --- | --- |
    | `Assisted-by:` | AI helped write, fix or analyse the change | agent |
    | `Generated-by:` | file or change is almost entirely AI output | agent, instead of `Assisted-by` |
    | `Signed-off-by:` | legal certification of the contribution | human only |
    | `Reviewed-by:`, `Tested-by:` | a person reviewed or ran it | human only |

    - Use the real model ID of the session; if unknown, ask.
    - List only analysis tools (e.g. Roslyn analyzers), not git, compilers or editors.
    - Do not add `Co-authored-by:` for an AI.
    - When squashing, keep every distinct `Assisted-by:` line.
    - In PR descriptions, state what AI did and what a human verified.

## Working Instructions

Before modifying code:

1. Inspect the relevant project structure.
2. Read its `README.md` and `pyproject.toml` when available.
3. Read the relevant API contract if the change involves OpenCode integration.
4. Identify the smallest set of files needed for the task.

While implementing:

1. Stay within the requested scope.
2. Avoid unrelated refactoring.
3. Preserve existing behavior unless explicitly asked to change it.
4. Add or update tests alongside the implementation.

After implementing:

1. Run relevant tests.
2. Run Ruff checks.
3. Report what changed.
4. Report tests and checks executed.
5. Clearly mention incomplete work, assumptions, and known limitations.

**Do not silently expand the task scope. If an architectural decision is necessary but ambiguous, explain the trade-off and ask before making a consequential change.**


