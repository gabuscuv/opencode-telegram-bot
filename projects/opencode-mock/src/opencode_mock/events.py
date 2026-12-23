"""SSE formatting and event type validation constants for OpenCode 2.6.7."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

# Event type enum from contracts/opencode/2.6.7/openapi.json (/api/event types parameter).
KNOWN_EVENT_TYPES = frozenset(
    {
        "location.shutdown",
        "models-dev.refreshed",
        "credential.updated",
        "credential.switched",
        "integration.updated",
        "provider.updated",
        "model.updated",
        "agent.updated",
        "session.created",
        "session.agent.selected",
        "session.model.selected",
        "session.moved",
        "session.renamed",
        "session.metadata.updated",
        "session.permissions",
        "session.viewed",
        "session.archived",
        "session.unarchived",
        "session.usage.updated",
        "session.deleted",
        "session.forked",
        "session.inbox.delivered",
        "session.inbox.enqueued",
        "session.inbox.cancelled",
        "session.inbox.delivery.changed",
        "session.execution.started",
        "session.execution.succeeded",
        "session.execution.failed",
        "session.execution.interrupted",
        "session.instructions.updated",
        "session.synthetic",
        "session.skill.activated",
        "session.shell.started",
        "session.shell.ended",
        "session.step.started",
        "session.step.first-token",
        "session.step.streamed",
        "session.step.ended",
        "session.step.failed",
        "session.text.started",
        "session.text.delta",
        "session.text.ended",
        "session.reasoning.started",
        "session.reasoning.delta",
        "session.reasoning.ended",
        "session.tool.input.started",
        "session.tool.input.delta",
        "session.tool.input.ended",
        "session.tool.called",
        "session.tool.durable",
        "session.tool.progress",
        "session.tool.success",
        "session.tool.failed",
        "session.retry.scheduled",
        "session.compaction.started",
        "session.compaction.delta",
        "session.compaction.ended",
        "session.compaction.failed",
        "session.revert.staged",
        "session.revert.cleared",
        "session.revert.committed",
        "filesystem.changed",
        "reference.updated",
        "permission.asked",
        "permission.replied",
        "plugin.updated",
        "project.updated",
        "worktree.updated",
        "worktree.resolved",
        "command.updated",
        "config.updated",
        "skill.updated",
        "pty.created",
        "pty.updated",
        "pty.exited",
        "pty.deleted",
        "persistent-pty.added",
        "persistent-pty.removed",
        "persistent-pty.updated",
        "shell.created",
        "shell.exited",
        "shell.deleted",
        "experimental.job.updated",
        "form.created",
        "form.replied",
        "form.cancelled",
        "websearch.updated",
        "experimental.push.updated",
        "artifact.updated",
        "session.asset.added",
        "session.asset.updated",
        "session.asset.removed",
        "session.status",
        "session.idle",
        "tui.prompt.append",
        "tui.command.execute",
        "tui.toast.show",
        "tui.session.select",
        "installation.updated",
        "installation.update-available",
        "vcs.branch.updated",
        "mcp.status.changed",
        "mcp.resources.changed",
        "experimental.mcp.event",
    }
)

_RPC_EVENT_PATTERN = re.compile(r"^rpc\.[\s\S]*?$")

MESSAGE_TYPE_VALUES = frozenset(
    {
        "agent-switched",
        "model-switched",
        "location-switched",
        "user",
        "synthetic",
        "system",
        "skill",
        "shell",
        "assistant",
        "compaction",
        "idle",
    }
)


def is_valid_event_type(event_type: str) -> bool:
    return event_type in KNOWN_EVENT_TYPES or bool(_RPC_EVENT_PATTERN.match(event_type))


def format_sse_event(event: Mapping[str, Any]) -> str:
    """Format one V2Event as an SSE frame (id, event, JSON data)."""
    lines: list[str] = []
    event_id = event.get("id")
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event['type']}")
    lines.append(f"data: {json.dumps(event, separators=(',', ':'), ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"
