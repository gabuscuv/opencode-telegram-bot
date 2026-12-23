
# Telegram Supervisor

The Telegram Supervisor is the user-facing interface and orchestration component of the OpenCode Supervisor repository.

It allows authorized users to submit development tasks to configured OpenCode instances, monitor their execution, interrupt running tasks, and receive execution results through Telegram.

## Responsibilities

The Telegram Supervisor is responsible for:

- Receiving and validating Telegram commands.
- Restricting access to authorized Telegram users.
- Managing configured OpenCode projects.
- Dispatching user-requested tasks.
- Maintaining independent execution queues per project.
- Monitoring OpenCode sessions and execution events.
- Handling task failures and interruptions.
- Reporting execution status and results to Telegram.
- Persisting task and session metadata.

It does not implement the development work itself. OpenCode agents remain responsible for executing the requested tasks.

## Design Principles

### User-controlled execution

The supervisor must only execute tasks explicitly requested by the user.

It must not:

- Invent development tasks.
- Autonomously initiate work.
- Modify project requirements without approval.
- Automatically retry failed tasks without an explicit policy.

### Independent project execution

Each configured OpenCode project has its own execution queue.

Different projects can execute tasks concurrently, but each project can have at most one active task.

For example:

```text
Blender
  [Task A] RUNNING
  [Task B] QUEUED
  [Task C] QUEUED

.NET
  [Task D] RUNNING
  [Task E] QUEUED
```

### API-based communication

All OpenCode communication must go through its HTTP API.

The supervisor must not:

- Access OpenCode workspaces directly.
- Execute commands inside OpenCode containers.
- Require Docker socket access.
- Modify existing OpenCode container configurations.

## Supported OpenCode Operations

The integration targets OpenCode 2.6.7.

The supervisor should implement only the API operations it actually needs:

- Retrieve server information.
- Create and retrieve sessions.
- Submit prompts.
- Monitor execution events.
- Retrieve session messages.
- Interrupt active executions.

Refer to the authoritative API specification:

```text
../../contracts/opencode/2.6.7/openapi.json
```

Prompt submission acceptance must be distinguished from actual task completion.

## Configuration

Configuration should be externalized.

Expected configuration includes:

- Telegram bot token.
- Authorized Telegram user IDs.
- OpenCode project definitions.
- OpenCode API base URLs.
- OpenCode authentication credentials.
- Default model settings.
- Project-specific model settings.
- Task execution limits and timeouts.

Secrets must be supplied through environment variables or another appropriate secret mechanism. Never commit actual credentials.

## Technology Stack

- Python 3.12+
- `uv`
- `python-telegram-bot`
- `httpx`
- `pydantic`
- `pydantic-settings`
- SQLite
- `pytest`
- `pytest-asyncio`
- Ruff

Prefer asynchronous APIs for Telegram updates, HTTP communication, and execution monitoring.

## Development

Install dependencies:

```bash
uv sync
```

Run the application:

```bash
uv run python -m telegram_supervisor.main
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

The supervisor must be testable without running real OpenCode instances.

Use the `opencode-mock` project for API integration tests.

Important test cases include:

- Telegram authorization.
- Command validation.
- Project selection.
- Task dispatch.
- Per-project execution serialization.
- Concurrent execution across projects.
- Queue ordering.
- OpenCode API errors.
- Execution success and failure.
- Execution interruption.
- Event stream disconnection and recovery.

## Scope Restrictions

This project must remain focused on task supervision.

Do not introduce unrelated functionality such as:

- Autonomous AI planning.
- Multi-agent orchestration.
- Development environment provisioning.
- Docker container lifecycle management.
- Workspace or source-code editing.
- Web dashboards.
- Additional communication platforms.

Implement additional capabilities only when explicitly requested.

