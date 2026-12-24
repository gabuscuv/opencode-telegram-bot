"""Domain interface and HTTPX implementation for the OpenCode 2.6.7 subset."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from types import TracebackType
from typing import Any, Literal, Never, Protocol, Self, TypeVar, runtime_checkable
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from telegram_supervisor.config import ProjectConfig
from telegram_supervisor.diagnostics import (
    redact_url,
    sanitize_diagnostic_text,
)
from telegram_supervisor.opencode_errors import (
    OpenCodeConnectionError,
    OpenCodeError,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTimeoutError,
)
from telegram_supervisor.opencode_models import (
    ActiveSessions,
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

    async def get_active_sessions(self) -> dict[str, str]:
        """Return currently active sessions mapped to their active status type."""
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
        """Subscribe to the complete SSE event stream as an async iterator.

        ``types`` is accepted for backward compatibility but ignored: no event
        filter query parameter is sent to OpenCode. Callers filter locally.
        """
        ...


def _format_validation_error(error: ValidationError) -> str:
    items: list[str] = []
    for item in error.errors(include_input=True, include_url=False):
        location = ".".join(str(part) for part in item["loc"])
        details = [f"{location}: {item['msg']}"]
        error_type = item.get("type")
        if isinstance(error_type, str) and error_type:
            details.append(f"error_type={error_type}")
        if error_type == "missing":
            details.append("actual_type=missing")
        elif "input" in item:
            details.append(f"actual_type={type(item.get('input')).__name__}")
        context = item.get("ctx")
        if isinstance(context, Mapping) and context.get("expected") is not None:
            details.append(f"expected={context['expected']}")
        items.append("; ".join(details))
    return " | ".join(items)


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
        self._base_url = str(project.base_url)
        self._safe_base_url = redact_url(self._base_url)
        password = project.password.get_secret_value() if project.password is not None else None
        self._secrets: tuple[str, ...] = (password,) if password else ()
        auth: httpx.BasicAuth | None = None
        if project.username is not None and project.password is not None:
            auth = httpx.BasicAuth(project.username, project.password.get_secret_value())
        base_url = self._base_url.rstrip("/") + "/"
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

    def _protocol_error(
        self,
        message: str,
        *,
        method: str | None = None,
        path: str | None = None,
        operation: str | None = None,
        response_excerpt: str | None = None,
    ) -> OpenCodeProtocolError:
        return OpenCodeProtocolError(
            message,
            project_id=self._project_id,
            base_url=self._safe_base_url,
            method=method,
            path=path,
            operation=operation,
            response_excerpt=response_excerpt,
            secrets=self._secrets,
        )

    def _response_excerpt(self, response: httpx.Response, *, limit: int = 500) -> str:
        try:
            text = response.text
        except Exception:
            try:
                text = response.content.decode("utf-8", errors="replace")
            except Exception:
                text = f"<{type(response).__name__} body unavailable>"
        return sanitize_diagnostic_text(text, secrets=self._secrets, max_length=limit)

    @staticmethod
    def _classify_connection_error(exc: BaseException) -> str:
        messages: list[str] = []
        current: BaseException | None = exc
        while current is not None and len(messages) < 4:
            messages.append(str(current).casefold())
            current = current.__cause__ or current.__context__
        text = " ".join(messages)
        if any(token in text for token in ("certificate", "ssl", "tls")):
            return "TLS/certificate error"
        if any(
            token in text
            for token in (
                "name or service not known",
                "nodename nor servname",
                "getaddrinfo",
                "name resolution",
                "temporary failure in name resolution",
                "no address associated",
                "dns",
            )
        ):
            return "DNS resolution failed"
        if "connection refused" in text:
            return "connection refused"
        if "connection reset" in text:
            return "connection reset"
        if isinstance(exc, httpx.ProxyError):
            return "proxy connection failed"
        if isinstance(exc, httpx.RemoteProtocolError):
            return "remote protocol error"
        return "connection failed"

    @staticmethod
    def _classify_timeout(exc: BaseException) -> str:
        if isinstance(exc, httpx.ConnectTimeout):
            return "connect timeout"
        if isinstance(exc, httpx.ReadTimeout):
            return "read timeout"
        if isinstance(exc, httpx.WriteTimeout):
            return "write timeout"
        if isinstance(exc, httpx.PoolTimeout):
            return "connection pool timeout"
        return "request timeout"

    def _connection_error(
        self,
        operation: str,
        *,
        method: str,
        path: str,
        exc: httpx.HTTPError,
    ) -> OpenCodeConnectionError:
        category = self._classify_connection_error(exc)
        cause_message = sanitize_diagnostic_text(
            str(exc) or repr(exc),
            secrets=self._secrets,
            max_length=500,
        )
        return OpenCodeConnectionError(
            operation,
            project_id=self._project_id,
            base_url=self._safe_base_url,
            method=method,
            path=path,
            category=category,
            cause_type=type(exc).__name__,
            cause_message=cause_message,
            retried=False,
            secrets=self._secrets,
        )

    def _timeout_error(
        self,
        operation: str,
        *,
        method: str,
        path: str,
        exc: httpx.TimeoutException,
    ) -> OpenCodeTimeoutError:
        category = self._classify_timeout(exc)
        cause_message = sanitize_diagnostic_text(
            str(exc) or repr(exc),
            secrets=self._secrets,
            max_length=500,
        )
        return OpenCodeTimeoutError(
            operation,
            project_id=self._project_id,
            base_url=self._safe_base_url,
            method=method,
            path=path,
            category=category,
            timeout_seconds=self._request_timeout,
            cause_type=type(exc).__name__,
            cause_message=cause_message,
            retried=False,
            secrets=self._secrets,
        )

    def _decode_json_object(
        self,
        response: httpx.Response,
        *,
        operation: str,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        excerpt = self._response_excerpt(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise self._protocol_error(
                f"Malformed JSON response for {operation}",
                method=method,
                path=path,
                operation=operation,
                response_excerpt=excerpt,
            ) from exc
        if not isinstance(payload, dict):
            raise self._protocol_error(
                f"Expected a JSON object response for {operation}; "
                f"actual_type={type(payload).__name__}",
                method=method,
                path=path,
                operation=operation,
                response_excerpt=excerpt,
            )
        return payload

    def _require_data(
        self,
        payload: Mapping[str, Any],
        *,
        operation: str,
        method: str,
        path: str,
        response_excerpt: str | None = None,
    ) -> Any:
        if "data" not in payload:
            keys = ", ".join(sorted(str(key) for key in payload)[:8]) or "(none)"
            raise self._protocol_error(
                f"Missing 'data' field in OpenCode response for {operation} (actual keys: {keys})",
                method=method,
                path=path,
                operation=operation,
                response_excerpt=response_excerpt,
            )
        return payload["data"]

    def _raise_http_error(
        self,
        response: httpx.Response,
        *,
        method: str,
        path: str,
    ) -> Never:
        response_excerpt = self._response_excerpt(response)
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
            project_id=self._project_id,
            base_url=self._safe_base_url,
            response_excerpt=response_excerpt,
            retried=False,
            secrets=self._secrets,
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
        logger.debug(
            "opencode.request project=%s instance=%s method=%s path=%s",
            self._project_id,
            self._safe_base_url,
            method,
            path,
        )
        started_at = time.perf_counter()
        try:
            response = await self._client.request(
                method,
                path,
                json=json_body,
                params=params,
            )
        except httpx.TimeoutException as exc:
            logger.debug(
                "opencode.request.failed project=%s instance=%s method=%s path=%s "
                "duration_ms=%.2f category=timeout",
                self._project_id,
                self._safe_base_url,
                method,
                path,
                (time.perf_counter() - started_at) * 1000,
            )
            raise self._timeout_error(
                operation,
                method=method,
                path=path,
                exc=exc,
            ) from exc
        except httpx.HTTPError as exc:
            logger.debug(
                "opencode.request.failed project=%s instance=%s method=%s path=%s "
                "duration_ms=%.2f category=connection",
                self._project_id,
                self._safe_base_url,
                method,
                path,
                (time.perf_counter() - started_at) * 1000,
            )
            raise self._connection_error(
                operation,
                method=method,
                path=path,
                exc=exc,
            ) from exc

        duration_ms = (time.perf_counter() - started_at) * 1000
        logger.debug(
            "opencode.response project=%s instance=%s method=%s path=%s status=%s duration_ms=%.2f",
            self._project_id,
            self._safe_base_url,
            method,
            path,
            response.status_code,
            duration_ms,
        )
        if response.status_code >= 400:
            self._raise_http_error(response, method=method, path=path)
        return self._decode_json_object(
            response,
            operation=operation,
            method=method,
            path=path,
        )

    def _parse_model(
        self,
        model_type: type[ModelT],
        payload: Any,
        *,
        context: str,
        method: str,
        path: str,
        response_excerpt: str | None = None,
    ) -> ModelT:
        try:
            return model_type.model_validate(payload)
        except ValidationError as exc:
            detail = _format_validation_error(exc)
            raise self._protocol_error(
                f"Malformed {context}: {detail}",
                method=method,
                path=path,
                response_excerpt=response_excerpt,
            ) from exc

    async def get_server_info(self) -> ServerInfo:
        path = "/api/info"
        payload = await self._request_json("GET", path)
        return self._parse_model(
            ServerInfo,
            payload,
            context="server info response",
            method="GET",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )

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
        path = "/api/session"
        payload = await self._request_json("GET", path, params=params or None)
        return self._parse_model(
            SessionList,
            payload,
            context="session list response",
            method="GET",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )

    async def get_active_sessions(self) -> dict[str, str]:
        path = "/api/session/active"
        payload = await self._request_json("GET", path)
        active = self._parse_model(
            ActiveSessions,
            payload,
            context="active sessions response",
            method="GET",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )
        return {session_id: item.type for session_id, item in active.data.items()}

    async def list_active_sessions(self) -> dict[str, str]:
        """Alias matching the OpenCode ``session.active`` operation name."""

        return await self.get_active_sessions()

    async def create_session(self, *, title: str | None = None) -> SessionInfo:
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        path = "/api/session"
        payload = await self._request_json("POST", path, json_body=body)
        data = self._require_data(payload, operation="create session", method="POST", path=path)
        return self._parse_model(
            SessionInfo,
            data,
            context="create session response",
            method="POST",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )

    async def get_session(self, session_id: str) -> SessionInfo:
        path = self._session_path(session_id)
        payload = await self._request_json("GET", path)
        data = self._require_data(payload, operation="get session", method="GET", path=path)
        return self._parse_model(
            SessionInfo,
            data,
            context="get session response",
            method="GET",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )

    async def send_prompt(self, session_id: str, prompt: str) -> InboxUser:
        path = self._session_path(session_id, "/prompt")
        payload = await self._request_json("POST", path, json_body={"text": prompt})
        data = self._require_data(payload, operation="send prompt", method="POST", path=path)
        return self._parse_model(
            InboxUser,
            data,
            context="prompt acceptance response",
            method="POST",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
        )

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
            method="GET",
            path=path,
            response_excerpt=sanitize_diagnostic_text(
                str(payload),
                secrets=self._secrets,
                max_length=500,
            ),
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
                "Unsupported assistant content block type(s) detected "
                "project=%s session=%s types=%s",
                self._project_id,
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
            raise self._protocol_error(
                "Malformed interrupt response: missing boolean 'interrupted' field "
                f"(actual_type={type(interrupted).__name__})",
                method="POST",
                path=path,
                operation=f"POST {path}",
                response_excerpt=sanitize_diagnostic_text(
                    str(payload),
                    secrets=self._secrets,
                    max_length=500,
                ),
            )
        return interrupted

    async def subscribe_events(
        self,
        *,
        types: Sequence[str] | None = None,
    ) -> AsyncIterator[OpenCodeEvent]:
        """Yield events from the unfiltered ``GET /api/event`` SSE stream.

        The optional ``types`` argument is accepted for compatibility but is
        intentionally ignored: OpenCode 2.6.7 rejects comma-joined filter
        values, and the monitor performs allowlist filtering locally.
        """

        if types is not None:
            logger.debug(
                "opencode.events.filter_ignored project=%s reason=client_side_filtering",
                self._project_id,
            )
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
                timeout=sse_timeout,
                headers={"Accept": "text/event-stream"},
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_http_error(response, method="GET", path="/api/event")
                content_type = response.headers.get("content-type", "")
                if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
                    raise self._protocol_error(
                        "Unexpected content type for GET /api/event "
                        f"(actual_type={content_type or 'missing'})",
                        method="GET",
                        path="/api/event",
                        operation=operation,
                        response_excerpt=content_type,
                    )
                try:
                    async for event in _iter_sse_events(response.aiter_lines()):
                        yield event
                except OpenCodeProtocolError as exc:
                    raise self._protocol_error(
                        str(exc),
                        method="GET",
                        path="/api/event",
                        operation=operation,
                    ) from exc
        except httpx.TimeoutException as exc:
            raise self._timeout_error(
                operation,
                method="GET",
                path="/api/event",
                exc=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise self._connection_error(
                operation,
                method="GET",
                path="/api/event",
                exc=exc,
            ) from exc
