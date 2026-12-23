# Agent Coordination

## Purpose

This directory contains the shared coordination state for the OpenCode Supervisor implementation.

It allows multiple agents to work independently while maintaining consistent project boundaries, implementation status and integration contracts.

The main agent is responsible for coordination and final integration.

## Rules

1. Read `STATUS.md`, `DECISIONS.md` and `INTERFACES.md` before starting work.
2. Read your own agent status file before modifying project files.
3. Only modify files belonging to your assigned project.
4. Never modify another agent's project files.
5. Record implementation progress in your own status file.
6. Record blockers immediately.
7. Do not silently change agreed interfaces.
8. Propose architectural changes through the main agent.
9. Do not mark a milestone complete without passing its acceptance criteria.
10. The main agent is responsible for updating shared status and approving integration.

## Agent Ownership

### Mock Agent

Owns:

`projects/opencode-mock/**`

May propose changes to:

- `coordination/INTERFACES.md`
- `coordination/DECISIONS.md`

Must not directly modify Telegram supervisor implementation.

### Telegram Agent

Owns:

`projects/telegram-bot/**`

May propose changes to:

- `coordination/INTERFACES.md`
- `coordination/DECISIONS.md`

Must not directly modify the mock implementation.

### Main Agent

Owns:

- `coordination/**`
- `docs/**`
- Root repository configuration.
- Cross-project integration.
- Final acceptance and validation.

## Shared File Update Protocol

Before modifying a shared coordination file:

1. Read its latest contents.
2. Prepare the proposed change.
3. Check that no other agent has changed the relevant section.
4. Update only the relevant section.
5. Do not replace the entire file unnecessarily.

If simultaneous writes are possible, the main agent must serialize updates to shared files.

Agents should submit proposals rather than directly editing shared files when coordination is ambiguous.

## Interface Change Protocol

Changes affecting communication between the mock and supervisor require explicit coordination.

The proposing agent must document:

- Current behavior.
- Proposed behavior.
- Reason for the change.
- Affected endpoints or data structures.
- Compatibility implications.
- Required test changes.

The main agent approves or rejects the proposal.

The mock API implementation and its tests are the source of truth for implemented behavior. `INTERFACES.md` records the agreed integration contract.

## Dependency Gate

The Telegram agent may implement its independent foundation while the mock is under development.

However, OpenCode API integration must remain blocked until:

1. The mock implementation is complete.
2. Its API tests pass.
3. Its implemented endpoint subset is documented.
4. The main agent accepts the mock milestone.

## Completion Protocol

When an agent finishes a milestone, it must update its own status file with:

- Completed work.
- Files changed.
- Tests executed.
- Test results.
- Known limitations.
- Remaining blockers.
- Handoff information.

The main agent reviews the implementation before updating `STATUS.md`.

