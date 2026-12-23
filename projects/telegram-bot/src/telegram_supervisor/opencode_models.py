"""Typed domain models for the accepted OpenCode 2.6.7 API subset."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
    created: float
    updated: float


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
    cost: float
    tokens: TokenUsage
    outcome: Literal["succeeded", "failed", "interrupted"] | None = None
    time: SessionTime
    title: str | None = None
    metadata: dict[str, Any] | None = None
    permissions: list[PermissionRule] | None = None
    location: LocationRef


class CreatedTime(_ResponseModel):
    created: float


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


class AssistantTextPart(_ResponseModel):
    type: Literal["text"]
    text: str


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
    time: CreatedTime
    type: Literal["assistant"] = "assistant"
    agent: str
    model: ModelRef
    content: list[AssistantTextPart]
    finish: str | None = None

    @property
    def text(self) -> str:
        """Return the concatenated assistant reply text."""

        return "".join(part.text for part in self.content)


class IdleMessage(_ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["idle"] = "idle"
    outcome: Literal["succeeded", "failed", "interrupted"]
    error: StructuredError | None = None


SessionMessage = Annotated[
    UserMessage | AssistantMessage | IdleMessage,
    Field(discriminator="type"),
]


class MessageCursor(_ResponseModel):
    previous: str | None = None
    next: str | None = None


class SessionMessages(_ResponseModel):
    data: list[SessionMessage]
    cursor: MessageCursor

    @property
    def assistant_texts(self) -> list[str]:
        """Return reply texts from all assistant messages in listing order."""

        return [message.text for message in self.data if isinstance(message, AssistantMessage)]

    @property
    def latest_idle(self) -> IdleMessage | None:
        """Return the most recent idle message, if one has been recorded."""

        idle_messages = [message for message in self.data if isinstance(message, IdleMessage)]
        return idle_messages[-1] if idle_messages else None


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
