"""Exceptions raised by the OpenCode client."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class OpenCodeError(Exception):
    """Base exception for OpenCode client communication failures."""


class OpenCodeConnectionError(OpenCodeError):
    """Raised when the OpenCode server cannot be reached or the connection fails."""

    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(f"OpenCode connection failed during {operation}")


class OpenCodeTimeoutError(OpenCodeError):
    """Raised when an OpenCode request or connection attempt times out."""

    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(f"OpenCode request timed out during {operation}")


class OpenCodeProtocolError(OpenCodeError):
    """Raised when a response or SSE stream does not follow the expected contract."""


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
    ) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.tag = tag
        self.message = message or f"HTTP {status_code} error"
        self.body = dict(body) if body is not None else None
        tag_suffix = f" {tag}" if tag else ""
        super().__init__(
            f"OpenCode HTTP {status_code}{tag_suffix} for {method} {path}: {self.message}"
        )
