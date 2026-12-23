"""Session message summarisation and readable Telegram history formatting."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from telegram_supervisor.opencode_models import (
    AgentSwitchedMessage,
    AssistantMessage,
    AssistantReasoningPart,
    AssistantTextPart,
    AssistantToolPart,
    CompactionMessage,
    IdleMessage,
    LocationSwitchedMessage,
    MessageTime,
    ModelSwitchedMessage,
    SessionMessages,
    ShellMessage,
    SkillMessage,
    StructuredError,
    SyntheticMessage,
    SystemMessage,
    UnsupportedMessage,
    UserMessage,
)

_PATCH_FILE_PATTERNS = (
    re.compile(r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$"),
    re.compile(r"^\*\*\* Move to:\s*(.+?)\s*$"),
    re.compile(r"^\+\+\+ (?:b/)?(.+?)\s*$"),
    re.compile(r"^--- (?:a/)?(.+?)\s*$"),
    re.compile(r"^diff --git a/\S+ b/(.+?)\s*$"),
)
_PATH_KEYS = frozenset(
    {
        "filepath",
        "file_path",
        "path",
        "file",
        "filename",
        "target_file",
        "destination",
        "target",
    }
)
_PATH_KEYS_NORMALIZED = frozenset(key.replace("_", "") for key in _PATH_KEYS)
_MODIFICATION_HINTS = (
    "edit",
    "write",
    "patch",
    "create",
    "delete",
    "remove",
    "rename",
    "move",
    "mkdir",
    "modify",
    "replace",
    "apply",
)
_SHELL_HINTS = ("bash", "shell", "terminal", "exec", "command")


@dataclass(frozen=True, slots=True)
class CommandExecution:
    tool_name: str
    command: str | None
    status: str
    output_excerpt: str | None = None
    error: str | None = None

    def display_command(self) -> str:
        return self.command or f"<{self.tool_name}>"


@dataclass(frozen=True, slots=True)
class CompletionSummary:
    final_response: str | None
    fallback_summary: str | None
    files: tuple[str, ...]
    commands: tuple[CommandExecution, ...]
    warnings: tuple[str, ...]
    unsupported_content_types: tuple[str, ...]
    incomplete: bool
    incomplete_reason: str | None = None


def format_timestamp(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%d/%m/%Y %H:%M UTC")
    except (OverflowError, OSError, ValueError):
        return None


def truncate_text(text: str, limit: int, *, label: str = "content") -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}\n… ({label} truncated; {len(text)} characters total)"


def _error_text(error: StructuredError | None) -> str | None:
    if error is None:
        return None
    if error.type and error.message:
        return f"{error.type}: {error.message}"
    return error.message or error.type or None


def _normalize_tool_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def _looks_like_modification_tool(name: str) -> bool:
    normalized = _normalize_tool_name(name)
    if normalized in {"read", "list", "glob", "grep", "search", "find"}:
        return False
    return any(hint in normalized for hint in _MODIFICATION_HINTS)


def _looks_like_shell_tool(name: str) -> bool:
    normalized = _normalize_tool_name(name)
    return any(hint in normalized for hint in _SHELL_HINTS)


def _stringify_scalar(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def _format_input_value(value: Any) -> str:
    scalar = _stringify_scalar(value)
    if scalar is not None:
        return truncate_text(scalar, 300, label="value")
    if isinstance(value, dict):
        pieces: list[str] = []
        for key, item in value.items():
            nested = _format_input_value(item)
            if nested:
                pieces.append(f"{key}={nested}")
        return ", ".join(pieces[:8])
    if isinstance(value, (list, tuple)):
        parts = [_format_input_value(item) for item in value[:8]]
        non_empty = [part for part in parts if part]
        joined = ", ".join(non_empty)
        if len(value) > 8:
            joined += f", … ({len(value)} items)"
        return joined
    return type(value).__name__


def format_tool_input(value: Any) -> str:
    """Render tool input as concise readable fields rather than raw JSON."""

    if value is None:
        return ""
    if isinstance(value, str):
        return truncate_text(value, 400, label="input")
    return truncate_text(_format_input_value(value), 400, label="input")


def _extract_paths_from_value(value: Any, *, key_is_path: bool = False) -> list[str]:
    paths: list[str] = []
    if isinstance(value, str):
        if key_is_path and value.strip():
            paths.append(value.strip())
        return paths
    if isinstance(value, dict):
        for key, item in value.items():
            key_norm = str(key).casefold().replace("_", "").replace("-", "")
            paths.extend(
                _extract_paths_from_value(
                    item,
                    key_is_path=key_norm in _PATH_KEYS_NORMALIZED,
                )
            )
    elif isinstance(value, (list, tuple)):
        for item in value:
            paths.extend(_extract_paths_from_value(item, key_is_path=key_is_path))
    return paths


def _extract_patch_paths(text: str) -> list[str]:
    paths: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        for pattern in _PATCH_FILE_PATTERNS:
            match = pattern.match(stripped)
            if not match:
                continue
            candidate = match.group(1).strip()
            if candidate and candidate != "/dev/null":
                paths.append(candidate)
    return paths


def _extract_modified_files(tool: AssistantToolPart) -> list[str]:
    if not _looks_like_modification_tool(tool.name):
        return []
    input_value = tool.state.input
    paths = _extract_paths_from_value(input_value)
    if isinstance(input_value, str):
        paths.extend(_extract_patch_paths(input_value))
    elif isinstance(input_value, dict):
        for key, value in input_value.items():
            key_lower = str(key).casefold().replace("_", "")
            if isinstance(value, str) and any(
                marker in key_lower for marker in ("patch", "diff", "content", "input")
            ):
                paths.extend(_extract_patch_paths(value))
    for part in tool.output_files:
        candidate = part.name or part.uri
        if candidate and not candidate.startswith("data:") and not candidate.startswith("http"):
            paths.append(candidate)
    return paths


def _extract_command(tool: AssistantToolPart) -> str | None:
    input_value = tool.state.input
    if isinstance(input_value, dict):
        for key in ("command", "cmd", "script", "code"):
            value = input_value.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(input_value, str) and _looks_like_shell_tool(tool.name):
        if input_value.strip():
            return input_value.strip()
    elif _looks_like_shell_tool(tool.name):
        return f"<{tool.name}>"
    return None


def _extract_tool_output(tool: AssistantToolPart) -> str | None:
    text = tool.output_text.strip()
    if text:
        return text
    metadata = tool.state.metadata
    if isinstance(metadata, dict):
        parts: list[str] = []
        for key in ("output", "stdout", "stderr", "result"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        if parts:
            return "\n".join(parts)
    for part in tool.output_files:
        details = [part.name or part.uri, part.mime]
        text = f"[file] {' — '.join(part for part in details if part)}"
        return text if not tool.output_text else f"{tool.output_text}\n{text}"
    if tool.output_files:
        return f"[file output: {len(tool.output_files)} file(s)]"
    return None


def _quote_output_excerpt(output_text: str | None, limit: int = 400) -> str | None:
    if not output_text:
        return None
    compact = " / ".join(line.strip() for line in output_text.splitlines() if line.strip())
    if not compact:
        return None
    return truncate_text(compact, limit, label="output")


def analyze_messages(messages: SessionMessages) -> CompletionSummary:
    """Extract a final reply plus files, commands, and warnings from messages."""

    assistant_messages = messages.assistant_messages
    final_response: str | None = None
    if assistant_messages:
        last_text = assistant_messages[-1].text
        if last_text.strip():
            final_response = last_text

    files: list[str] = []
    commands: list[CommandExecution] = []
    warnings: list[str] = []
    unsupported_types: list[str] = []

    def add_file(path: str) -> None:
        cleaned = path.strip().strip("'\"")
        if cleaned and cleaned not in files:
            files.append(cleaned)

    def add_warning(text: str) -> None:
        if text and text not in warnings:
            warnings.append(text)

    for message in messages.data:
        if not isinstance(message, AssistantMessage):
            continue

        for content_type in message.unsupported_content_types:
            if content_type not in unsupported_types:
                unsupported_types.append(content_type)
            add_warning(
                "Unsupported assistant content block type "
                f"'{content_type}' was not included in the summary."
            )

        if message.finish in {"length", "content-filter", "error"}:
            add_warning(
                f"Assistant response finished with '{message.finish}' and may be incomplete."
            )
        if message.error is not None:
            error_text = _error_text(message.error)
            if error_text:
                add_warning(f"Assistant message reported an error: {error_text}")

        for tool in message.tool_parts:
            status = (tool.state.status or "unknown").strip().lower() or "unknown"
            error_text = _error_text(tool.state.error)
            output_text = _extract_tool_output(tool)
            output_excerpt = _quote_output_excerpt(output_text)

            for path in _extract_modified_files(tool):
                add_file(path)

            command = _extract_command(tool)
            if command is not None:
                commands.append(
                    CommandExecution(
                        tool_name=tool.name,
                        command=command,
                        status=status,
                        output_excerpt=output_excerpt,
                        error=error_text,
                    )
                )

            if status == "error" or error_text:
                detail = f": {error_text}" if error_text else ""
                add_warning(f"Tool '{tool.name}' failed{detail}")
            elif status in {"running", "streaming"}:
                add_warning(f"Tool '{tool.name}' had not completed when the session stopped.")

    idle = messages.latest_idle
    if idle is not None and idle.outcome != "succeeded":
        error_text = _error_text(idle.error)
        detail = f": {error_text}" if error_text else ""
        add_warning(f"Session ended with outcome '{idle.outcome}'{detail}")

    fallback_summary: str | None = None
    incomplete = final_response is None
    incomplete_reason: str | None = None
    if final_response is None:
        if not messages.data:
            incomplete_reason = "No session messages were available."
        elif assistant_messages:
            last_assistant = assistant_messages[-1]
            reasoning = last_assistant.reasoning_text.strip()
            if reasoning:
                fallback_summary = (
                    "Latest assistant reasoning (no final text response was recorded):\n"
                    + truncate_text(reasoning, 800, label="reasoning")
                )
            else:
                earlier_texts = [
                    message.text.strip()
                    for message in assistant_messages[:-1]
                    if message.text.strip()
                ]
                if earlier_texts:
                    fallback_summary = (
                        "Earlier assistant text (final response was unavailable):\n"
                        + truncate_text(earlier_texts[-1], 800, label="assistant text")
                    )
                else:
                    incomplete_reason = (
                        "No final assistant text response was found in the session history."
                    )
        else:
            incomplete_reason = "No assistant response was found in the session history."

    return CompletionSummary(
        final_response=final_response,
        fallback_summary=fallback_summary,
        files=tuple(files),
        commands=tuple(commands),
        warnings=tuple(warnings),
        unsupported_content_types=tuple(unsupported_types),
        incomplete=incomplete,
        incomplete_reason=incomplete_reason,
    )


def format_completion_details(
    summary: CompletionSummary,
    *,
    include_fallback: bool = False,
) -> str | None:
    """Format non-reply completion details for notification/status text."""

    lines: list[str] = []
    if include_fallback and summary.final_response is None and summary.fallback_summary:
        lines.append("Best available assistant context:")
        lines.append(summary.fallback_summary)
    if summary.files:
        lines.append("Files created or modified:")
        lines.extend(f"- {path}" for path in summary.files)
    if summary.commands:
        lines.append("Commands and tests:")
        for command in summary.commands:
            status_text = command.status
            if command.error and command.error not in status_text:
                status_text = f"{status_text} — {command.error}"
            line = f"- {command.tool_name}: {command.display_command()} [{status_text}]"
            if command.output_excerpt:
                line += f" — {command.output_excerpt}"
            lines.append(line)
    if summary.warnings:
        lines.append("Warnings and limitations:")
        lines.extend(f"- {warning}" for warning in summary.warnings)
    if summary.incomplete:
        reason = summary.incomplete_reason or "The final assistant response was unavailable."
        lines.append(f"Summary incomplete: {reason}")
    return "\n".join(lines) if lines else None


def format_session_summary(
    messages: SessionMessages,
    *,
    max_response_length: int = 1500,
) -> str:
    """Build a compact useful summary for a selected session."""

    summary = analyze_messages(messages)
    parts: list[str] = []
    if summary.final_response is not None:
        parts.append(
            "Summary:\n"
            + truncate_text(summary.final_response, max_response_length, label="response")
        )
    elif summary.fallback_summary is not None:
        parts.append("Best available summary:\n" + summary.fallback_summary)
    else:
        parts.append("No assistant response is available yet.")
    details = format_completion_details(summary)
    if details:
        parts.append(details)
    return "\n\n".join(parts)


def _message_time(message: object) -> float | None:
    time = getattr(message, "time", None)
    if isinstance(time, (MessageTime,)) or (time is not None and hasattr(time, "created")):
        created = getattr(time, "created", None)
        if isinstance(created, (int, float)):
            return float(created)
    return None


def _format_tool_block(tool: AssistantToolPart) -> str:
    lines = [f"Tool: {tool.name} (id: {tool.id}) [{tool.state.status}]"]
    input_text = format_tool_input(tool.state.input)
    if input_text:
        lines.append(f"Input: {input_text}")
    output_text = _extract_tool_output(tool)
    if output_text:
        lines.append("Output:")
        lines.append(truncate_text(output_text, 1200, label="tool output"))
    error_text = _error_text(tool.state.error)
    if error_text:
        lines.append(f"Error: {error_text}")
    return "\n".join(lines)


def _format_assistant_message(
    message: AssistantMessage,
    *,
    max_text_length: int,
) -> str:
    sections: list[str] = []
    for part in message.content:
        if isinstance(part, AssistantTextPart):
            if part.text:
                sections.append(truncate_text(part.text, max_text_length, label="text"))
        elif isinstance(part, AssistantReasoningPart):
            if part.text:
                sections.append(
                    "[reasoning]\n" + truncate_text(part.text, max_text_length, label="reasoning")
                )
        elif isinstance(part, AssistantToolPart):
            sections.append(_format_tool_block(part))
        else:
            sections.append(f"[unsupported content block: {part.type}]")
    if not sections:
        sections.append("(no content)")
    return "\n".join(sections)


def _format_user_attachments(message: UserMessage) -> str:
    notes: list[str] = []
    if message.files:
        names: list[str] = []
        for item in message.files:
            if isinstance(item, dict):
                candidate = item.get("name") or item.get("uri") or item.get("filename")
                if isinstance(candidate, str) and candidate:
                    names.append(candidate)
        if names:
            notes.append("Attachments: " + ", ".join(names))
        else:
            notes.append(f"Attachments: {len(message.files)} file(s)")
    if message.agents:
        names = [
            str(item.get("name"))
            for item in message.agents
            if isinstance(item, dict) and item.get("name")
        ]
        if names:
            notes.append("Agents mentioned: " + ", ".join(names))
    if message.skills:
        names = [
            str(item.get("name") or item.get("id"))
            for item in message.skills
            if isinstance(item, dict) and (item.get("name") or item.get("id"))
        ]
        if names:
            notes.append("Skills mentioned: " + ", ".join(names))
    return "\n".join(notes)


def format_latest_message_summary(
    message: object,
    *,
    max_length: int = 160,
) -> str:
    """Return a concise one-line description of the latest session message."""

    timestamp = format_timestamp(_message_time(message))
    prefix = f"[{timestamp}] " if timestamp else ""
    if isinstance(message, UserMessage):
        author = "User"
        body = message.text
    elif isinstance(message, AssistantMessage):
        author = "Assistant"
        body = message.text.strip()
        if not body:
            reasoning = message.reasoning_text.strip()
            if reasoning:
                body = f"[reasoning] {reasoning}"
            elif message.tool_parts:
                names = ", ".join(tool.name for tool in message.tool_parts[:3])
                body = f"[tool activity: {names}]"
            else:
                body = "(no content)"
    elif isinstance(message, IdleMessage):
        author = "Idle"
        error_text = _error_text(message.error)
        body = message.outcome
        if error_text:
            body += f" ({error_text})"
    elif isinstance(message, SystemMessage):
        author = "System"
        body = message.text
    elif isinstance(message, SyntheticMessage):
        author = "Synthetic"
        body = message.text
    elif isinstance(message, SkillMessage):
        author = "Skill"
        body = f"{message.name}: {message.text}"
    elif isinstance(message, ShellMessage):
        author = "Shell"
        body = f"{message.command} [{message.status}]"
    elif isinstance(message, CompactionMessage):
        author = "Compaction"
        body = f"[{message.status}]"
        if message.summary:
            body += f" {message.summary}"
    elif isinstance(message, AgentSwitchedMessage):
        author = "Agent"
        body = f"switched to {message.agent}"
    elif isinstance(message, ModelSwitchedMessage):
        author = "Model"
        body = f"switched to {message.model.provider_id}/{message.model.id}"
    elif isinstance(message, LocationSwitchedMessage):
        author = "Location"
        body = f"switched to {message.location.directory}"
    elif isinstance(message, UnsupportedMessage):
        author = "Message"
        body = f"[unsupported message type: {message.type}]"
    else:
        author = "Message"
        body = type(message).__name__
    compact = " ".join(str(body).split())
    if len(compact) > max_length:
        compact = f"{compact[:max_length].rstrip()}… [truncated; {len(str(body))} chars]"
    return f"{prefix}{author}: {compact}"


def format_session_message(
    message: object,
    *,
    max_text_length: int = 3000,
) -> str:
    """Render one OpenCode session message as readable text."""

    timestamp = format_timestamp(_message_time(message))
    prefix = f"[{timestamp}] " if timestamp else ""

    if isinstance(message, UserMessage):
        body = truncate_text(message.text, max_text_length, label="text")
        attachments = _format_user_attachments(message)
        if attachments:
            body = f"{body}\n{attachments}" if body else attachments
        return f"{prefix}User:\n{body}"

    if isinstance(message, AssistantMessage):
        body = _format_assistant_message(message, max_text_length=max_text_length)
        return f"{prefix}Assistant:\n{body}"

    if isinstance(message, IdleMessage):
        label = message.outcome.capitalize()
        error_text = _error_text(message.error)
        line = f"{prefix}Idle: {label}"
        if error_text:
            line += f" ({error_text})"
        return line

    if isinstance(message, SystemMessage):
        body = truncate_text(message.text, max_text_length, label="text")
        if message.description:
            body += f"\n({message.description})"
        return f"{prefix}System:\n{body}"

    if isinstance(message, SyntheticMessage):
        body = truncate_text(message.text, max_text_length, label="text")
        if message.description:
            body += f"\n({message.description})"
        return f"{prefix}Synthetic:\n{body}"

    if isinstance(message, SkillMessage):
        return f"{prefix}Skill: {message.name} ({message.skill})\n" + truncate_text(
            message.text, max_text_length, label="text"
        )

    if isinstance(message, ShellMessage):
        details = [f"Shell: {message.command}", f"[{message.status}]"]
        if message.exit_code is not None:
            details.append(f"exit={message.exit_code}")
        body = " ".join(details)
        output_text = None
        if isinstance(message.output, dict):
            candidate = message.output.get("output")
            if isinstance(candidate, str) and candidate.strip():
                output_text = candidate
        if output_text:
            body += "\n" + truncate_text(output_text, 1200, label="shell output")
        return prefix + body

    if isinstance(message, CompactionMessage):
        body = f"Compaction [{message.status}]"
        if message.reason:
            body += f" ({message.reason})"
        if message.summary:
            body += "\n" + truncate_text(message.summary, max_text_length, label="summary")
        error_text = _error_text(message.error)
        if error_text:
            body += f"\nError: {error_text}"
        return prefix + body

    if isinstance(message, AgentSwitchedMessage):
        if message.previous:
            return f"{prefix}Agent switched: {message.previous} -> {message.agent}"
        return f"{prefix}Agent selected: {message.agent}"

    if isinstance(message, ModelSwitchedMessage):
        current = f"{message.model.provider_id}/{message.model.id}"
        if message.previous:
            previous = f"{message.previous.provider_id}/{message.previous.id}"
            return f"{prefix}Model switched: {previous} -> {current}"
        return f"{prefix}Model selected: {current}"

    if isinstance(message, LocationSwitchedMessage):
        location = message.location.directory
        if message.subpath:
            location = f"{location}/{message.subpath}"
        return f"{prefix}Location switched: {location}"

    if isinstance(message, UnsupportedMessage):
        return f"{prefix}Message [{message.type}] (unsupported message type)"

    return f"{prefix}Message ({type(message).__name__})"
