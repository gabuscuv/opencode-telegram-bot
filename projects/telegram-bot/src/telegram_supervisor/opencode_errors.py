"""Exceptions raised by the OpenCode client with rich, secret-safe diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from telegram_supervisor.diagnostics import redact_url, sanitize_diagnostic_text


class OpenCodeError(Exception):
    """Base exception for OpenCode client communication failures."""


def _location_suffix(
    *,
    project_id: str | None,
    base_url: str | None,
) -> str:
    parts: list[str] = []
    if project_id:
        parts.append(f"project {project_id!r}")
    if base_url:
        parts.append(f"instance {redact_url(base_url)}")
    return f" for {', '.join(parts)}" if parts else ""


def _retry_suffix(retried: bool) -> str:
    return "; request was retried" if retried else "; request was not retried"


class OpenCodeConnectionError(OpenCodeError):
    """Raised when the OpenCode server cannot be reached or the connection fails."""

    def __init__(
        self,
        operation: str,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
        method: str | None = None,
        path: str | None = None,
        category: str = "connection failed",
        cause_type: str | None = None,
        cause_message: str | None = None,
        retried: bool = False,
        secrets: Sequence[str] = (),
    ) -> None:
        self.operation = operation
        self.project_id = project_id
        self.base_url = redact_url(base_url) if base_url else None
        self.method = method
        self.path = path
        self.category = category
        self.cause_type = cause_type
        self.cause_message = (
            sanitize_diagnostic_text(cause_message, secrets=secrets, max_length=500)
            if cause_message
            else None
        )
        self.retried = retried
        location = _location_suffix(project_id=project_id, base_url=base_url)
        message = f"OpenCode connection failed{location} during {operation}: {category}"
        if self.cause_type or self.cause_message:
            cause_parts = [part for part in (self.cause_type, self.cause_message) if part]
            message += f" (underlying: {': '.join(cause_parts)})"
        message += _retry_suffix(retried)
        super().__init__(message)


class OpenCodeTimeoutError(OpenCodeError):
    """Raised when an OpenCode request or connection attempt times out."""

    def __init__(
        self,
        operation: str,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
        method: str | None = None,
        path: str | None = None,
        category: str = "request timeout",
        timeout_seconds: float | None = None,
        cause_type: str | None = None,
        cause_message: str | None = None,
        retried: bool = False,
        secrets: Sequence[str] = (),
    ) -> None:
        self.operation = operation
        self.project_id = project_id
        self.base_url = redact_url(base_url) if base_url else None
        self.method = method
        self.path = path
        self.category = category
        self.timeout_seconds = timeout_seconds
        self.cause_type = cause_type
        self.cause_message = (
            sanitize_diagnostic_text(cause_message, secrets=secrets, max_length=500)
            if cause_message
            else None
        )
        self.retried = retried
        location = _location_suffix(project_id=project_id, base_url=base_url)
        timeout_text = f" after {timeout_seconds:g}s" if timeout_seconds is not None else ""
        message = (
            f"OpenCode request timed out{timeout_text}{location} during {operation} ({category})"
        )
        if self.cause_type or self.cause_message:
            cause_parts = [part for part in (self.cause_type, self.cause_message) if part]
            message += f" (underlying: {': '.join(cause_parts)})"
        message += _retry_suffix(retried)
        super().__init__(message)


class OpenCodeProtocolError(OpenCodeError):
    """Raised when a response or SSE stream does not follow the expected contract."""

    def __init__(
        self,
        message: str,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
        method: str | None = None,
        path: str | None = None,
        operation: str | None = None,
        response_excerpt: str | None = None,
        secrets: Sequence[str] = (),
    ) -> None:
        self.project_id = project_id
        self.base_url = redact_url(base_url) if base_url else None
        self.method = method
        self.path = path
        self.operation = operation or (
            f"{method} {path}" if method is not None and path is not None else None
        )
        self.response_excerpt = (
            sanitize_diagnostic_text(response_excerpt, secrets=secrets, max_length=500)
            if response_excerpt
            else None
        )
        safe_message = sanitize_diagnostic_text(message, secrets=secrets, max_length=1000)
        location = _location_suffix(project_id=project_id, base_url=base_url)
        parts = [safe_message]
        context: list[str] = []
        if location:
            context.append(location.strip())
        if self.operation:
            context.append(f"operation={self.operation}")
        if context:
            parts.append(f"[{'; '.join(context)}]")
        if self.response_excerpt:
            parts.append(f"[response excerpt: {self.response_excerpt}]")
        super().__init__(" ".join(parts))


class OpenCodeHTTPError(OpenCodeError):
    """Raised when OpenCode returns an HTTP error response."""

    def __init__(
        self,
        status_code: int,
        *,
        method: str,
        path: str,
        tag: str | None = None,
        message: str | None = None,
        body: Mapping[str, Any] | None = None,
        project_id: str | None = None,
        base_url: str | None = None,
        response_excerpt: str | None = None,
        retried: bool = False,
        secrets: Sequence[str] = (),
    ) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.tag = tag
        self.message = (
            sanitize_diagnostic_text(message, secrets=secrets, max_length=500)
            if message is not None
            else f"HTTP {status_code} error"
        )
        self.body = dict(body) if body is not None else None
        self.project_id = project_id
        self.base_url = redact_url(base_url) if base_url else None
        self.response_excerpt = (
            sanitize_diagnostic_text(response_excerpt, secrets=secrets, max_length=500)
            if response_excerpt
            else None
        )
        self.retried = retried
        tag_suffix = f" {tag}" if tag else ""
        location = _location_suffix(project_id=project_id, base_url=base_url)
        text = (
            f"OpenCode HTTP {status_code}{tag_suffix}{location} for {method} {path}: {self.message}"
        )
        if self.response_excerpt and self.body is not None:
            text += f" [response excerpt: {self.response_excerpt}]"
        text += _retry_suffix(retried)
        super().__init__(text)
