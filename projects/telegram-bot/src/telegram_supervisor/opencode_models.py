"""Typed domain models for the accepted OpenCode 2.6.7 API subset."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator


class _ResponseModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class ServerPaths(_ResponseModel):
    tmp: str


class ServerInfo(_ResponseModel):
    version: str
    pid: int
    hostname: str | None = None
    urls: list[str]
    paths: ServerPaths
    capabilities: dict[str, Any] | None = None


class ModelRef(_ResponseModel):
    id: str
    provider_id: str = Field(alias="providerID")
    variant: str | None = None


class LocationRef(_ResponseModel):
    directory: str


class PermissionRule(_ResponseModel):
    action: str
    resource: str
    effect: Literal["allow", "deny", "ask"]


class SessionTime(_ResponseModel):
    created: float | None = None
    updated: float | None = None
    busy: float | None = None
    idle: float | None = None
    viewed: float | None = None
    archived: float | None = None


class TokenCache(_ResponseModel):
    read: float = 0.0
    write: float = 0.0


class TokenUsage(_ResponseModel):
    input: float = 0.0
    output: float = 0.0
    reasoning: float = 0.0
    cache: TokenCache = Field(default_factory=TokenCache)


class SessionInfo(_ResponseModel):
    id: str
    parent_id: str | None = Field(default=None, alias="parentID")
    project_id: str = Field(alias="projectID")
    agent: str | None = None
    model: ModelRef | None = None
    cost: float = 0.0
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    outcome: str | None = None
    time: SessionTime = Field(default_factory=SessionTime)
    title: str | None = None
    metadata: dict[str, Any] | None = None
    permissions: list[PermissionRule] | None = None
    location: LocationRef


class SessionActive(_ResponseModel):
    """One entry in ``GET /api/session/active``; 2.6.7 currently uses ``running``."""

    type: str


class ActiveSessions(_ResponseModel):
    data: dict[str, SessionActive]


class CreatedTime(_ResponseModel):
    created: float


class MessageTime(_ResponseModel):
    created: float
    first_token: float | None = Field(default=None, alias="firstToken")
    streamed: float | None = None
    ran: float | None = None
    completed: float | None = None


class UserPayload(_ResponseModel):
    text: str
    metadata: dict[str, Any] | None = None


class InboxUser(_ResponseModel):
    id: str
    session_id: str = Field(alias="sessionID")
    time: CreatedTime
    type: Literal["user"] = "user"
    payload: UserPayload
    delivery: Literal["steer", "queue"]


class StructuredError(_ResponseModel):
    type: str
    message: str


# --- Assistant content blocks -------------------------------------------------


class AssistantTextPart(_ResponseModel):
    type: Literal["text"]
    text: str


class AssistantReasoningPart(_ResponseModel):
    type: Literal["reasoning"]
    text: str
    time: MessageTime | None = None


class ToolTextPart(_ResponseModel):
    type: Literal["text"]
    text: str


class ToolFilePart(_ResponseModel):
    type: Literal["file"]
    uri: str
    mime: str
    name: str | None = None


class UnsupportedToolContentPart(_ResponseModel):
    """Preserves a non-text tool output block that is not in the 2.6.7 subset."""

    type: str
    raw: dict[str, Any] = Field(default_factory=dict)


def _parse_tool_content_part(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value
    if not isinstance(value, dict):
        raise ValueError("tool content block must be an object")
    block_type = value.get("type")
    if not isinstance(block_type, str) or not block_type:
        raise ValueError("tool content block is missing a string 'type'")
    if block_type == "text":
        return ToolTextPart.model_validate(value)
    if block_type == "file":
        return ToolFilePart.model_validate(value)
    return UnsupportedToolContentPart(type=block_type, raw=dict(value))


ToolContentPart = Annotated[
    ToolTextPart | ToolFilePart | UnsupportedToolContentPart,
    BeforeValidator(_parse_tool_content_part),
]


class AssistantToolState(_ResponseModel):
    """Tolerant representation of the documented tool-state variants."""

    status: str
    input: Any = None
    metadata: dict[str, Any] | None = None
    content: list[ToolContentPart] = Field(default_factory=list)
    error: StructuredError | None = None

    @field_validator("content", mode="before")
    @classmethod
    def _default_content(cls, value: Any) -> Any:
        return [] if value is None else value


class AssistantToolPart(_ResponseModel):
    type: Literal["tool"]
    id: str
    name: str
    executed: bool | None = None
    state: AssistantToolState
    time: MessageTime | None = None

    @property
    def status(self) -> str:
        return self.state.status

    @property
    def output_text(self) -> str:
        return "\n".join(
            part.text for part in self.state.content if isinstance(part, ToolTextPart) and part.text
        )

    @property
    def output_files(self) -> list[ToolFilePart]:
        return [part for part in self.state.content if isinstance(part, ToolFilePart)]


class UnsupportedAssistantContentPart(_ResponseModel):
    """Preserves an assistant content block whose type is outside the contract subset."""

    type: str
    raw: dict[str, Any] = Field(default_factory=dict)


def _parse_assistant_content_part(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value
    if not isinstance(value, dict):
        raise ValueError("assistant content block must be an object")
    block_type = value.get("type")
    if not isinstance(block_type, str) or not block_type:
        raise ValueError("assistant content block is missing a string 'type'")
    if block_type == "text":
        return AssistantTextPart.model_validate(value)
    if block_type == "reasoning":
        return AssistantReasoningPart.model_validate(value)
    if block_type == "tool":
        return AssistantToolPart.model_validate(value)
    return UnsupportedAssistantContentPart(type=block_type, raw=dict(value))


AssistantContentPart = Annotated[
    AssistantTextPart
    | AssistantReasoningPart
    | AssistantToolPart
    | UnsupportedAssistantContentPart,
    BeforeValidator(_parse_assistant_content_part),
]


# --- Session messages ---------------------------------------------------------


class UserMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["user"] = "user"
    text: str
    metadata: dict[str, Any] | None = None
    files: list[dict[str, Any]] | None = None
    agents: list[dict[str, Any]] | None = None
    skills: list[dict[str, Any]] | None = None


class AssistantMessage(_ResponseModel):
    id: str
    time: MessageTime
    type: Literal["assistant"] = "assistant"
    agent: str
    model: ModelRef
    content: list[AssistantContentPart]
    finish: str | None = None
    metadata: dict[str, Any] | None = None
    error: StructuredError | None = None
    cost: float | None = None

    @property
    def text(self) -> str:
        """Return concatenated ordinary text blocks (not reasoning/tool output)."""

        return "".join(part.text for part in self.content if isinstance(part, AssistantTextPart))

    @property
    def reasoning_text(self) -> str:
        return "\n".join(
            part.text for part in self.content if isinstance(part, AssistantReasoningPart)
        )

    @property
    def tool_parts(self) -> list[AssistantToolPart]:
        return [part for part in self.content if isinstance(part, AssistantToolPart)]

    @property
    def unsupported_content_types(self) -> list[str]:
        return [
            part.type for part in self.content if isinstance(part, UnsupportedAssistantContentPart)
        ]


class IdleMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["idle"] = "idle"
    outcome: Literal["succeeded", "failed", "interrupted"]
    error: StructuredError | None = None


class SystemMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["system"] = "system"
    text: str
    description: str | None = None


class SyntheticMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["synthetic"] = "synthetic"
    text: str
    description: str | None = None


class SkillMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["skill"] = "skill"
    skill: str
    name: str
    text: str


class ShellMessage(_ResponseModel):
    id: str
    time: MessageTime
    type: Literal["shell"] = "shell"
    shell_id: str = Field(alias="shellID")
    command: str
    status: str
    exit_code: int | str | None = Field(default=None, alias="exit")
    output: dict[str, Any] | None = None


class CompactionMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["compaction"] = "compaction"
    status: str
    reason: str | None = None
    summary: str | None = None
    error: StructuredError | None = None


class AgentSwitchedMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["agent-switched"] = "agent-switched"
    agent: str
    previous: str | None = None


class ModelSwitchedMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["model-switched"] = "model-switched"
    model: ModelRef
    previous: ModelRef | None = None


class LocationSwitchedMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["location-switched"] = "location-switched"
    location: LocationRef
    project_id: str | None = Field(default=None, alias="projectID")
    subpath: str | None = None
    previous: dict[str, Any] | None = None


class UnsupportedMessage(_ResponseModel):
    id: str | None = None
    time: MessageTime | None = None
    type: str
    raw: dict[str, Any] = Field(default_factory=dict)


_MESSAGE_MODELS: dict[str, type[_ResponseModel]] = {
    "user": UserMessage,
    "assistant": AssistantMessage,
    "idle": IdleMessage,
    "system": SystemMessage,
    "synthetic": SyntheticMessage,
    "skill": SkillMessage,
    "shell": ShellMessage,
    "compaction": CompactionMessage,
    "agent-switched": AgentSwitchedMessage,
    "model-switched": ModelSwitchedMessage,
    "location-switched": LocationSwitchedMessage,
}


def _parse_session_message(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value
    if not isinstance(value, dict):
        raise ValueError("session message must be an object")
    message_type = value.get("type")
    if not isinstance(message_type, str) or not message_type:
        raise ValueError("session message is missing a string 'type'")
    model_type = _MESSAGE_MODELS.get(message_type)
    if model_type is None:
        return UnsupportedMessage(type=message_type, raw=dict(value))
    return model_type.model_validate(value)


SessionMessage = Annotated[
    UserMessage
    | AssistantMessage
    | IdleMessage
    | SystemMessage
    | SyntheticMessage
    | SkillMessage
    | ShellMessage
    | CompactionMessage
    | AgentSwitchedMessage
    | ModelSwitchedMessage
    | LocationSwitchedMessage
    | UnsupportedMessage,
    BeforeValidator(_parse_session_message),
]


class MessageCursor(_ResponseModel):
    previous: str | None = None
    next: str | None = None


class SessionMessages(_ResponseModel):
    data: list[SessionMessage]
    cursor: MessageCursor

    @property
    def assistant_messages(self) -> list[AssistantMessage]:
        return [message for message in self.data if isinstance(message, AssistantMessage)]

    @property
    def assistant_texts(self) -> list[str]:
        """Return non-empty reply texts from assistant messages in listing order."""

        return [message.text for message in self.assistant_messages if message.text]

    @property
    def latest_idle(self) -> IdleMessage | None:
        """Return the most recent idle message, if one has been recorded."""

        idle_messages = [message for message in self.data if isinstance(message, IdleMessage)]
        return idle_messages[-1] if idle_messages else None


class SessionList(_ResponseModel):
    data: list[SessionInfo]
    cursor: MessageCursor


# Alternate descriptive name for callers.
SessionsResponse = SessionList


class EventDurable(_ResponseModel):
    aggregate_id: str = Field(alias="aggregateID")
    seq: int
    version: int


class OpenCodeEvent(_ResponseModel):
    id: str
    type: str
    data: dict[str, Any]
    created: float | None = None
    durable: EventDurable | None = None
    location: LocationRef | None = None

    @property
    def session_id(self) -> str | None:
        value = self.data.get("sessionID")
        if isinstance(value, str):
            return value
        if self.durable is not None:
            return self.durable.aggregate_id
        return None

    @property
    def error(self) -> dict[str, Any] | None:
        value = self.data.get("error")
        return value if isinstance(value, dict) else None
