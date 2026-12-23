"""Pydantic request and response models matching the OpenCode 2.6.7 schemas."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import Scenario


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


SessionID = Annotated[str, Field(pattern=r"^ses.*")]
MessageID = Annotated[str, Field(pattern=r"^msg_.*")]
EventID = Annotated[str, Field(pattern=r"^evt_.*")]


def model_json(model: BaseModel) -> dict[str, Any]:
    """Serialize a response model without schema-forbidden null optional fields."""
    return model.model_dump(mode="json", exclude_none=True)


# --- Requests -----------------------------------------------------------------


class ModelRefInput(StrictModel):
    id: str
    providerID: str
    variant: str | None = None


class LocationRefInput(StrictModel):
    directory: str


class PermissionRuleInput(StrictModel):
    action: str
    resource: str
    effect: Literal["allow", "deny", "ask"]


class SessionCreateRequest(StrictModel):
    id: SessionID | None = None
    parentID: SessionID | None = None
    title: str | None = None
    agent: str | None = None
    model: ModelRefInput | None = None
    location: LocationRefInput | None = None
    metadata: dict[str, Any] | None = None
    permissions: list[PermissionRuleInput] | None = None


class PromptMentionInput(StrictModel):
    start: float
    end: float
    text: str


class InlineFileSourceInput(StrictModel):
    type: Literal["inline"]


class UriFileSourceInput(StrictModel):
    type: Literal["uri"]
    uri: str


FileSourceInput = Annotated[InlineFileSourceInput | UriFileSourceInput, Field(discriminator="type")]


class PromptFileAttachmentInput(StrictModel):
    uri: str
    source: FileSourceInput | None = None
    name: str | None = None
    description: str | None = None
    mention: PromptMentionInput | None = None


class PromptAgentAttachmentInput(StrictModel):
    name: str
    mention: PromptMentionInput | None = None


class PromptSkillAttachmentInput(StrictModel):
    id: str
    mention: PromptMentionInput | None = None


class PromptRequest(StrictModel):
    id: MessageID | None = None
    text: str
    files: list[PromptFileAttachmentInput] | None = None
    agents: list[PromptAgentAttachmentInput] | None = None
    skills: list[PromptSkillAttachmentInput] | None = None
    metadata: dict[str, Any] | None = None
    delivery: Literal["steer", "queue"] | None = None
    resume: bool | None = None


# --- Responses ----------------------------------------------------------------


class ServerPaths(ResponseModel):
    tmp: str


class ServerInfo(ResponseModel):
    version: str
    pid: int
    hostname: str | None = None
    urls: list[str]
    paths: ServerPaths


class CreatedTime(ResponseModel):
    created: float


class SessionTime(ResponseModel):
    created: float
    updated: float


class TokenCache(ResponseModel):
    read: float = 0.0
    write: float = 0.0


class TokenUsage(ResponseModel):
    input: float = 0.0
    output: float = 0.0
    reasoning: float = 0.0
    cache: TokenCache = Field(default_factory=TokenCache)


class ModelRef(ResponseModel):
    id: str
    providerID: str
    variant: str | None = None


class LocationRef(ResponseModel):
    directory: str


class PermissionRule(ResponseModel):
    action: str
    resource: str
    effect: Literal["allow", "deny", "ask"]


class SessionInfo(ResponseModel):
    id: str
    parentID: str | None = None
    projectID: str
    agent: str | None = None
    model: ModelRef | None = None
    cost: float = 0.0
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    outcome: Literal["succeeded", "failed", "interrupted"] | None = None
    time: SessionTime
    title: str | None = None
    metadata: dict[str, Any] | None = None
    permissions: list[PermissionRule] | None = None
    location: LocationRef


class SessionResponse(ResponseModel):
    data: SessionInfo


class UserPayload(ResponseModel):
    text: str
    metadata: dict[str, Any] | None = None


class InboxUser(ResponseModel):
    id: str
    sessionID: str
    time: CreatedTime
    type: Literal["user"] = "user"
    payload: UserPayload
    delivery: Literal["steer", "queue"] = "steer"


class SessionInboxUserResponse(ResponseModel):
    data: InboxUser


class InboxUserItem(ResponseModel):
    type: Literal["user"] = "user"
    payload: UserPayload
    delivery: Literal["steer", "queue"]


class StructuredError(ResponseModel):
    type: str
    message: str


class UserMessage(ResponseModel):
    id: str
    metadata: dict[str, Any] | None = None
    time: CreatedTime
    text: str
    type: Literal["user"] = "user"
    files: list[dict[str, Any]] | None = None
    agents: list[dict[str, Any]] | None = None
    skills: list[dict[str, Any]] | None = None


class AssistantText(ResponseModel):
    type: Literal["text"] = "text"
    text: str


class AssistantTime(ResponseModel):
    created: float


class AssistantMessage(ResponseModel):
    id: str
    time: AssistantTime
    type: Literal["assistant"] = "assistant"
    agent: str
    model: ModelRef
    content: list[AssistantText]
    finish: Literal["stop"] | None = None


class IdleMessage(ResponseModel):
    id: str
    time: CreatedTime
    type: Literal["idle"] = "idle"
    outcome: Literal["succeeded", "failed", "interrupted"]
    error: StructuredError | None = None


SessionMessage = UserMessage | AssistantMessage | IdleMessage


def session_messages_response(messages: list[SessionMessage]) -> dict[str, Any]:
    return {
        "data": [model_json(message) for message in messages],
        "cursor": {"previous": None, "next": None},
    }


class SessionInterruptResponse(ResponseModel):
    interrupted: bool


class ScenarioAdminRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario: Scenario
    session_id: str | None = None
