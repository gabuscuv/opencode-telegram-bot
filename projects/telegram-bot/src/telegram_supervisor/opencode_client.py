"""Domain interface and HTTPX implementation for the OpenCode 2.6.7 subset."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from types import TracebackType
from typing import Any, Literal, Never, Protocol, Self, TypeVar, runtime_checkable
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.opencode_models import (
    InboxUser,
    OpenCodeEvent,
    ServerInfo,
    SessionInfo,
    SessionList,
    SessionMessages,
)

logger = logging.getLogger(__name__)

__all__ = [
    "HttpOpenCodeClient",
    "OpenCodeClient",
    "OpenCodeConnectionError",
    "OpenCodeError",
    "OpenCodeEvent",
    "OpenCodeHTTPError",
    "OpenCodeProtocolError",
    "OpenCodeTimeoutError",
]

ModelT = TypeVar("ModelT", bound=BaseModel)


@runtime_checkable
class OpenCodeClient(Protocol):
    """Domain-oriented interface for the accepted OpenCode API subset.

    The concrete HTTP implementation is :class:`HttpOpenCodeClient`. Prompt
    submission returns acceptance only; execution completion must be monitored
    through events or session/message retrieval.
    """

    async def get_server_info(self) -> ServerInfo:
        """Retrieve server information and availability."""
        ...

    async def list_sessions(
        self,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        search: str | None = None,
        parent_id: str | None = None,
        archived: bool | None = None,
        directory: str | None = None,
        project: str | None = None,
        subpath: str | None = None,
        cursor: str | None = None,
    ) -> SessionList:
        """List sessions on the configured OpenCode instance."""
        ...

    async def create_session(self, *, title: str | None = None) -> SessionInfo:
        """Create a session, optionally with a title."""
        ...

    async def get_session(self, session_id: str) -> SessionInfo:
        """Retrieve session metadata and execution outcome."""
        ...

    async def send_prompt(self, session_id: str, prompt: str) -> InboxUser:
        """Submit a prompt and return the accepted inbox item."""
        ...

    async def get_messages(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        message_type: str | None = None,
        cursor: str | None = None,
    ) -> SessionMessages:
        """List session messages, including assistant and idle entries."""
        ...

    async def interrupt(self, session_id: str, *, resume: bool | None = None) -> bool:
        """Request interruption and return whether an active execution was stopped."""
        ...

    def subscribe_events(
        self,
        *,
        types: Sequence[str] | None = None,
    ) -> AsyncIterator[OpenCodeEvent]:
        """Subscribe to the SSE event stream as an async iterator."""
        ...


def _format_validation_error(error: ValidationError) -> str:
    items: list[str] = []
    for item in error.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in item["loc"])
        items.append(f"{location}: {item['msg']}")
    return "; ".join(items)


def _parse_sse_event(
    raw_data: str,
    *,
    event_header: str | None,
    id_header: str | None,
) -> OpenCodeEvent:
    try:
        decoded = json.loads(raw_data)
    except json.JSONDecodeError as exc:
        raise OpenCodeProtocolError("Malformed JSON in OpenCode SSE event") from exc
    if not isinstance(decoded, dict):
        raise OpenCodeProtocolError("OpenCode SSE event data must be a JSON object")
    try:
        event = OpenCodeEvent.model_validate(decoded)
    except ValidationError as exc:
        detail = _format_validation_error(exc)
        raise OpenCodeProtocolError(f"Malformed OpenCode SSE event payload: {detail}") from exc
    if event_header is not None and event_header != event.type:
        raise OpenCodeProtocolError(
            f"SSE event header {event_header!r} does not match payload type {event.type!r}"
        )
    if id_header is not None and id_header != event.id:
        raise OpenCodeProtocolError(
            f"SSE id header {id_header!r} does not match payload id {event.id!r}"
        )
    return event


async def _iter_sse_events(lines: AsyncIterator[str]) -> AsyncIterator[OpenCodeEvent]:
    event_id: str | None = None
    event_name: str | None = None
    data_lines: list[str] = []

    async for raw_line in lines:
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                yield _parse_sse_event(
                    "\n".join(data_lines),
                    event_header=event_name,
                    id_header=event_id,
                )
            event_id = None
            event_name = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue

        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if not separator:
            value = ""

        if field == "id":
            event_id = value
        elif field == "event":
            event_name = value
        elif field == "data":
            data_lines.append(value)
        # Standard SSE fields not used by the OpenCode contract are ignored.

    if data_lines:
        raise OpenCodeProtocolError("OpenCode event stream ended with an incomplete SSE frame")


class HttpOpenCodeClient:
    """HTTPX client for the accepted OpenCode 2.6.7 endpoint subset.

    Regular requests use ``ProjectConfig.request_timeout_seconds``. The SSE
    subscription uses the same value as its connect/timeout budget but sets the
    read timeout to ``None`` so long-running executions without heartbeat frames
    are not terminated by a short read timeout.
    """

    def __init__(
        self,
        project: ProjectConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._project_id = project.id
        self._request_timeout = project.request_timeout_seconds
        auth: httpx.BasicAuth | None = None
        if project.username is not None and project.password is not None:
            auth = httpx.BasicAuth(project.username, project.password.get_secret_value())
        base_url = str(project.base_url).rstrip("/") + "/"
        self._client = httpx.AsyncClient(
            base_url=base_url,
            auth=auth,
            timeout=httpx.Timeout(project.request_timeout_seconds),
            transport=transport,
            trust_env=False,
        )

    def __repr__(self) -> str:
        return f"HttpOpenCodeClient(project_id={self._project_id!r})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTPX client and connection pool."""

        await self._client.aclose()

    @staticmethod
    def _session_path(session_id: str, suffix: str = "") -> str:
        encoded_id = quote(session_id, safe="")
        return f"/api/session/{encoded_id}{suffix}"

    @staticmethod
    def _decode_json_object(response: httpx.Response, *, operation: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise OpenCodeProtocolError(f"Malformed JSON response for {operation}") from exc
        if not isinstance(payload, dict):
            raise OpenCodeProtocolError(f"Expected a JSON object response for {operation}")
        return payload

    @staticmethod
    def _require_data(payload: Mapping[str, Any], *, operation: str) -> Any:
        if "data" not in payload:
            raise OpenCodeProtocolError(f"Missing data field in OpenCode response for {operation}")
        return payload["data"]

    @staticmethod
    def _raise_http_error(response: httpx.Response, *, method: str, path: str) -> Never:
        body: dict[str, Any] | None = None
        tag: str | None = None
        message: str | None = None
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            body = parsed
            raw_tag = parsed.get("_tag")
            if isinstance(raw_tag, str) and raw_tag:
                tag = raw_tag
            raw_message = parsed.get("message")
            if isinstance(raw_message, str) and raw_message:
                message = raw_message
        if message is None:
            message = response.reason_phrase or f"HTTP {response.status_code} error"
        raise OpenCodeHTTPError(
            response.status_code,
            method=method,
            path=path,
            tag=tag,
            message=message,
            body=body,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        operation = f"{method} {path}"
        try:
            response = await self._client.request(
                method,
                path,
                json=json_body,
                params=params,
            )
        except httpx.TimeoutException as exc:
            raise OpenCodeTimeoutError(operation) from exc
        except httpx.HTTPError as exc:
            raise OpenCodeConnectionError(operation) from exc

        if response.status_code >= 400:
            self._raise_http_error(response, method=method, path=path)
        return self._decode_json_object(response, operation=operation)

    @staticmethod
    def _parse_model(model_type: type[ModelT], payload: Any, *, context: str) -> ModelT:
        try:
            return model_type.model_validate(payload)
        except ValidationError as exc:
            detail = _format_validation_error(exc)
            raise OpenCodeProtocolError(f"Malformed {context}: {detail}") from exc

    async def get_server_info(self) -> ServerInfo:
        payload = await self._request_json("GET", "/api/info")
        return self._parse_model(ServerInfo, payload, context="server info response")

    async def list_sessions(
        self,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        search: str | None = None,
        parent_id: str | None = None,
        archived: bool | None = None,
        directory: str | None = None,
        project: str | None = None,
        subpath: str | None = None,
        cursor: str | None = None,
    ) -> SessionList:
        params: list[tuple[str, str]] = []
        if limit is not None:
            params.append(("limit", str(limit)))
        if order is not None:
            params.append(("order", order))
        if search is not None:
            params.append(("search", search))
        if parent_id is not None:
            params.append(("parentID", parent_id))
        if archived is not None:
            params.append(("archived", "true" if archived else "false"))
        if directory is not None:
            params.append(("directory", directory))
        if project is not None:
            params.append(("project", project))
        if subpath is not None:
            params.append(("subpath", subpath))
        if cursor is not None:
            params.append(("cursor", cursor))
        payload = await self._request_json("GET", "/api/session", params=params or None)
        return self._parse_model(SessionList, payload, context="session list response")

    async def create_session(self, *, title: str | None = None) -> SessionInfo:
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        payload = await self._request_json("POST", "/api/session", json_body=body)
        data = self._require_data(payload, operation="create session")
        return self._parse_model(SessionInfo, data, context="create session response")

    async def get_session(self, session_id: str) -> SessionInfo:
        path = self._session_path(session_id)
        payload = await self._request_json("GET", path)
        data = self._require_data(payload, operation="get session")
        return self._parse_model(SessionInfo, data, context="get session response")

    async def send_prompt(self, session_id: str, prompt: str) -> InboxUser:
        path = self._session_path(session_id, "/prompt")
        payload = await self._request_json("POST", path, json_body={"text": prompt})
        data = self._require_data(payload, operation="send prompt")
        return self._parse_model(InboxUser, data, context="prompt acceptance response")

    async def get_messages(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        message_type: str | None = None,
        cursor: str | None = None,
    ) -> SessionMessages:
        path = self._session_path(session_id, "/message")
        params: list[tuple[str, str]] = []
        if limit is not None:
            params.append(("limit", str(limit)))
        if order is not None:
            params.append(("order", order))
        if message_type is not None:
            params.append(("type", message_type))
        if cursor is not None:
            params.append(("cursor", cursor))
        payload = await self._request_json("GET", path, params=params or None)
        messages = self._parse_model(
            SessionMessages,
            payload,
            context="session messages response",
        )
        unsupported_content = sorted(
            {
                content_type
                for message in messages.assistant_messages
                for content_type in message.unsupported_content_types
            }
        )
        if unsupported_content:
            logger.warning(
                "Session %s contains unsupported assistant content block type(s): %s",
                session_id,
                ", ".join(unsupported_content),
            )
        return messages

    async def interrupt(self, session_id: str, *, resume: bool | None = None) -> bool:
        path = self._session_path(session_id, "/interrupt")
        params: dict[str, str] | None = None
        if resume is not None:
            params = {"resume": "true" if resume else "false"}
        payload = await self._request_json("POST", path, params=params)
        interrupted = payload.get("interrupted")
        if not isinstance(interrupted, bool):
            raise OpenCodeProtocolError(
                "Malformed interrupt response: missing boolean interrupted field"
            )
        return interrupted

    async def subscribe_events(
        self,
        *,
        types: Sequence[str] | None = None,
    ) -> AsyncIterator[OpenCodeEvent]:
        params: list[tuple[str, str]] | None = None
        if types is not None:
            type_list = [types] if isinstance(types, str) else list(types)
            if type_list:
                params = [("types", ",".join(type_list))]
        sse_timeout = httpx.Timeout(
            connect=self._request_timeout,
            read=None,
            write=self._request_timeout,
            pool=self._request_timeout,
        )
        operation = "GET /api/event"
        try:
            async with self._client.stream(
                "GET",
                "/api/event",
                params=params,
                timeout=sse_timeout,
                headers={"Accept": "text/event-stream"},
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_http_error(response, method="GET", path="/api/event")
                content_type = response.headers.get("content-type", "")
                if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
                    raise OpenCodeProtocolError("Unexpected content type for GET /api/event")
                async for event in _iter_sse_events(response.aiter_lines()):
                    yield event
        except httpx.TimeoutException as exc:
            raise OpenCodeTimeoutError(operation) from exc
        except httpx.HTTPError as exc:
            raise OpenCodeConnectionError(operation) from exc
