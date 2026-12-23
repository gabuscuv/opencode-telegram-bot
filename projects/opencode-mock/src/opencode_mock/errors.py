"""Explicit API error types and encoded error builders."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """Error that maps directly to an OpenCode-style JSON error response."""

    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        super().__init__(body.get("message", "API error"))
        self.status_code = status_code
        self.body = body


def invalid_request_error(
    message: str,
    *,
    kind: str | None = None,
    field: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"_tag": "InvalidRequestError", "message": message}
    if kind is not None:
        body["kind"] = kind
    if field is not None:
        body["field"] = field
    return body


def session_not_found_error(session_id: str) -> dict[str, Any]:
    return {
        "_tag": "SessionNotFoundError",
        "sessionID": session_id,
        "message": f"Session not found: {session_id}",
    }


def conflict_error(message: str, *, resource: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"_tag": "ConflictError", "message": message}
    if resource is not None:
        body["resource"] = resource
    return body


def invalid_cursor_error(message: str) -> dict[str, Any]:
    return {"_tag": "InvalidCursorError", "message": message}
