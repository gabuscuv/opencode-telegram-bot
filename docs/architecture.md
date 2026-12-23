
# Architecture

## 1. Overview

OpenCode Supervisor is a lightweight orchestration system for controlling multiple independent OpenCode instances through a centralized Telegram interface.

The architecture separates user interaction, task orchestration, OpenCode communication, and API testing.

The system consists of:

1. **Telegram Interface** — Receives commands and reports results.
2. **Supervisor Core** — Validates requests, manages tasks, and coordinates execution.
3. **OpenCode Client** — Communicates with configured OpenCode HTTP APIs.
4. **Persistence** — Stores task metadata and execution state.
5. **OpenCode API Mock** — Provides a deterministic testing environment.

The supervisor does not execute development work itself. OpenCode agents are responsible for implementing user-requested tasks.

## 2. High-Level Architecture

```mermaid
flowchart TB
    User[Authorized Telegram User]

    subgraph Supervisor["Telegram Supervisor"]
        Telegram[Telegram Interface]
        Core[Supervisor Core]
        Dispatcher[Task Dispatcher]
        Queues[Per-Project Queues]
        Monitor[Execution Monitor]
        Client[OpenCode HTTP Client]
        DB[(SQLite)]
    end

    subgraph Existing["Existing OpenCode Environments"]
        Blender[OpenCode Blender]
        Dotnet[OpenCode .NET]
    end

    subgraph Testing["Development and Testing"]
        Mock[OpenCode API Mock]
    end

    User <-->|Telegram API| Telegram
    Telegram <--> Core
    Core --> Dispatcher
    Dispatcher --> Queues
    Queues --> Client
    Client <-->|HTTP API / SSE| Blender
    Client <-->|HTTP API / SSE| Dotnet
    Client <-->|HTTP API / SSE| Mock

    Monitor --> Client
    Core <--> DB
    Dispatcher <--> DB
    Monitor <--> DB
```

The mock is used during development and testing. It is not part of the production execution path.

## 3. Component Responsibilities

### 3.1 Telegram Interface

The Telegram interface is the entry point for user interaction.

Responsibilities:

- Receive Telegram updates.
- Parse and validate commands.
- Identify the requesting Telegram user.
- Enforce authorization.
- Forward validated requests to the supervisor core.
- Report task status and results.
- Deliver execution errors and notifications.

The Telegram layer must not contain task scheduling or OpenCode-specific execution logic.

This separation allows other interfaces, such as a CLI or web interface, to be added later without changing the supervisor core.

### 3.2 Supervisor Core

The supervisor core coordinates the application's behavior.

Responsibilities:

- Manage configured OpenCode projects.
- Validate task requests.
- Create and track task records.
- Coordinate task dispatch.
- Manage task lifecycle transitions.
- Handle cancellation and interruption requests.
- Coordinate execution monitoring.
- Produce status information for the interface.

The supervisor is user-driven.

It must never independently create development tasks or initiate work without an explicit user request.

### 3.3 Task Dispatcher

The dispatcher is responsible for sending accepted tasks to OpenCode instances.

Each configured project has an independent execution queue.

The dispatcher must enforce:

- Maximum one active task per project.
- Independent execution between different projects.
- FIFO queue ordering by default.
- No concurrent execution of two tasks in the same project.
- Explicit handling of queued-task cancellation.
- Recovery from dispatch and communication failures.

Example:

```text
                    Dispatcher
                         |
             +-----------+-----------+
             |                       |
             v                       v
        Blender Queue           .NET Queue
             |                       |
        Task A: RUNNING         Task D: RUNNING
        Task B: QUEUED          Task E: QUEUED
        Task C: QUEUED
```

Blender and .NET can execute simultaneously.

Tasks within the same project execute sequentially.

### 3.4 OpenCode HTTP Client

The HTTP client encapsulates all communication with OpenCode.

Responsibilities:

- Connect to configured OpenCode servers.
- Authenticate when required.
- Retrieve server information.
- Create and retrieve sessions.
- Submit prompts.
- Retrieve session messages.
- Subscribe to execution events.
- Interrupt active executions.

The client must use the OpenCode API specification supplied in:

```text
contracts/opencode/2.6.7/openapi.json
```

The client must not assume that prompt submission means execution has completed.

### 3.5 Execution Monitor

The execution monitor tracks the actual execution state of submitted tasks.

It is responsible for:

- Consuming OpenCode execution events.
- Associating events with the appropriate project, task, and session.
- Updating task state.
- Detecting successful completion.
- Detecting execution failures.
- Detecting interruptions.
- Handling disconnected event streams.
- Reconciling state after reconnection.

Execution status must be based on OpenCode's actual execution lifecycle, not merely the HTTP response received after submitting a prompt.

### 3.6 Persistence

SQLite stores the minimum information required to manage tasks and recover application state.

Expected information includes:

- Task identifiers.
- Project identifiers.
- Telegram requester identifiers.
- Task descriptions.
- OpenCode session identifiers.
- Task status.
- Creation and update timestamps.
- Execution outcome.
- Relevant error information.

Do not persist complete OpenCode event histories or message contents unless a concrete requirement justifies it.

### 3.7 OpenCode API Mock

The mock is an independent development and testing project.

It implements only the OpenCode API subset required by the supervisor.

Responsibilities:

- Simulate OpenCode sessions.
- Accept prompt submissions.
- Simulate asynchronous execution.
- Publish compatible execution events.
- Support interruption.
- Provide deterministic execution scenarios.

It must not contain supervisor or Telegram logic.

## 4. Task Lifecycle

Every user-requested task follows a controlled lifecycle.

```mermaid
stateDiagram-v2
    [*] --> QUEUED: Task accepted
    QUEUED --> DISPATCHING: Project available
    QUEUED --> CANCELLED: User cancels

    DISPATCHING --> RUNNING: Execution started
    DISPATCHING --> FAILED: Dispatch failure
    DISPATCHING --> QUEUED: Recoverable failure

    RUNNING --> SUCCEEDED: Execution succeeded
    RUNNING --> FAILED: Execution failed
    RUNNING --> INTERRUPTING: User requests interruption

    INTERRUPTING --> INTERRUPTED: Execution interrupted
    INTERRUPTING --> RUNNING: Interruption unsuccessful

    SUCCEEDED --> [*]
    FAILED --> [*]
    INTERRUPTED --> [*]
    CANCELLED --> [*]
```

### Task States

| State | Description |
|---|---|
| `QUEUED` | Accepted and waiting for its project to become available. |
| `DISPATCHING` | Being submitted to OpenCode. |
| `RUNNING` | OpenCode execution has started. |
| `INTERRUPTING` | An interruption has been requested. |
| `SUCCEEDED` | Execution completed successfully. |
| `FAILED` | Execution terminated with an error. |
| `INTERRUPTED` | Execution was successfully interrupted. |
| `CANCELLED` | Cancelled before execution started. |

Terminal states must not transition back into active states.

A new execution requires a new task record.

### Prompt Submission and Completion

Submitting a prompt and completing a task are separate operations.

The expected sequence is:

1. Create or select an OpenCode session.
2. Submit the user-requested prompt.
3. Receive the prompt submission response.
4. Monitor execution events.
5. Detect the terminal execution event.
6. Retrieve relevant session messages when necessary.
7. Update the task record.
8. Notify the user.

A successful HTTP response from the prompt endpoint only confirms that the request was accepted. It does not confirm that the development task succeeded.

## 5. Concurrency Model

Concurrency is isolated by project.

The following rules apply:

- Each project has one execution queue.
- Each project can have at most one active task.
- Different projects can execute simultaneously.
- Queued tasks must preserve their ordering.
- A task must not be dispatched twice.
- An active task must retain its project execution slot until a terminal state is confirmed or recovery logic safely reconciles it.

Example:

```text
Blender:
  Task A -> RUNNING
  Task B -> QUEUED

.NET:
  Task C -> RUNNING
  Task D -> QUEUED
```

Task A and Task C execute concurrently.

Task B must wait for Task A to finish. Task D must wait for Task C to finish.

## 6. OpenCode Communication

### API Version

The initial integration targets OpenCode 2.6.7.

The authoritative contract is:

```text
contracts/opencode/2.6.7/openapi.json
```

All request paths, parameters, payloads, and response structures must be verified against this specification.

### Configured Instances

The initial deployment is expected to contain:

| Project ID | OpenCode Environment |
|---|---|
| `blender` | Existing OpenCode Blender environment |
| `dotnet` | Existing OpenCode .NET environment |

Project IDs are supervisor configuration identifiers, not assumptions about OpenCode session identifiers.

### Communication

The supervisor communicates with OpenCode using:

- HTTP requests for session and prompt operations.
- Server-Sent Events for execution monitoring.
- HTTP requests for session message retrieval and interruption.

The exact event names and payload structures must follow the supplied API contract.

### Authentication

OpenCode credentials must be configured externally.

The HTTP client must support HTTP Basic Authentication when enabled by the target server.

Credentials must never be:

- Hardcoded.
- Committed to Git.
- Included in Telegram responses.
- Written to application logs.

## 7. Error Handling and Recovery

The supervisor must distinguish between failures in its own infrastructure and failures in OpenCode execution.

Examples:

| Failure | Expected handling |
|---|---|
| Telegram API unavailable | Report or recover from interface failure. |
| OpenCode server unavailable | Mark communication failure and prevent unsafe redispatch. |
| Prompt submission rejected | Record dispatch failure. |
| Execution fails | Mark task as `FAILED`. |
| SSE connection drops | Reconnect and reconcile execution state. |
| Interruption fails | Keep execution state active until its actual outcome is known. |
| Supervisor restarts | Recover persisted tasks and reconcile non-terminal executions. |

Never automatically submit a duplicate prompt simply because an HTTP request timed out.

The request may have reached OpenCode even if the supervisor did not receive its response.

Recovery must first determine whether the original operation created or started an execution.

## 8. Security and Isolation

The supervisor is intended to run independently from existing OpenCode environments.

Security requirements:

- No Docker socket access.
- No direct workspace mounts.
- No unnecessary container privileges.
- Restricted Telegram user authorization.
- Externalized credentials.
- Private network communication with OpenCode instances.
- No public exposure of internal mock control endpoints.
- No weakening of existing OpenCode container security.

The supervisor should communicate with OpenCode through dedicated Docker networks or another explicitly configured private network.

## 9. Deployment Architecture

The supervisor should be deployable as an independent Docker service.

Existing OpenCode containers remain independently managed.

Conceptually:

```text
Docker Host
│
├── telegram-supervisor
│   ├── Telegram interface
│   ├── Supervisor core
│   ├── OpenCode client
│   └── SQLite persistence
│
├── opencode-blender
│   └── Existing OpenCode environment
│
└── opencode-dotnet
    └── Existing OpenCode environment
```

The supervisor requires network access to the OpenCode HTTP APIs, but does not require access to their filesystems or Docker management interfaces.

The mock server should be started independently during development and testing.

## 10. Repository Boundaries

| Component | Repository location | Responsibility |
|---|---|---|
| Telegram interface | `projects/telegram-bot` | Telegram communication |
| Supervisor core | `projects/telegram-bot` | Task coordination |
| OpenCode HTTP client | `projects/telegram-bot` | API integration |
| Task persistence | `projects/telegram-bot` | Task metadata |
| API mock | `projects/opencode-mock` | API simulation |
| API contract | `contracts/opencode/2.6.7` | OpenCode specification |
| Shared architecture | `docs/architecture.md` | System-level design |

The two Python projects must remain independently installable and testable.

## 11. Implementation Strategy

Implementation should proceed incrementally.

### Stage 1 — API Mock

- Inspect the supplied OpenCode API specification.
- Identify the minimum required endpoint subset.
- Implement session and prompt behavior.
- Implement execution event streaming.
- Implement interruption.
- Add deterministic test scenarios.
- Validate the mock independently.

### Stage 2 — OpenCode HTTP Client

- Implement server connectivity.
- Implement authentication.
- Implement session operations.
- Implement prompt submission.
- Implement event monitoring.
- Implement interruption.
- Test against the mock.

### Stage 3 — Supervisor Core

- Implement task models.
- Implement task persistence.
- Implement project queues.
- Implement dispatching.
- Implement execution monitoring.
- Implement error handling and recovery.

### Stage 4 — Telegram Interface

- Implement authorization.
- Implement command handling.
- Implement project selection.
- Implement task submission and cancellation.
- Implement status and result notifications.

### Stage 5 — Integration

- Test simultaneous execution across projects.
- Test sequential execution within each project.
- Test interruption and failure scenarios.
- Test supervisor restart and recovery.
- Validate against the existing OpenCode environments.

## 12. Design Constraints

The initial architecture deliberately excludes:

- Autonomous task planning.
- Multi-agent orchestration.
- Docker lifecycle management.
- Direct workspace manipulation.
- Web dashboards.
- Additional communication platforms.
- Distributed task brokers.
- Kubernetes deployment.
- Multiple supervisor instances.

These features should only be considered when a concrete requirement emerges.

The primary goal is a reliable, minimal supervisor that allows the user to control existing OpenCode environments through Telegram.

