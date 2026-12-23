"""Diagnostic formatting and secret/redaction utilities."""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SENSITIVE_QUERY_TOKENS = (
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "auth",
    "signature",
    "sig",
    "credential",
    "api",
    "access",
    "code",
)
_URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+")
_AUTH_HEADER_PATTERN = re.compile(r"(?i)(authorization\s*[:=]\s*(?:basic|bearer)\s+)[^\s,;]+")
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)((?:password|passwd|token|secret|api[_-]?key)\s*[=:]\s*)[^\s,;&]+"
)
_BOT_TOKEN_PATH_PATTERN = re.compile(r"(?i)(/bot)[^/?#\s]+")
_TELEGRAM_TOKEN_INLINE_PATTERN = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{10,}\b")


def redact_url(url: object) -> str:
    """Return a URL safe for messages/logs with credentials and sensitive query values hidden."""

    raw = str(url)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<invalid URL>"
    if not parts.scheme and not parts.netloc:
        return raw

    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    # Userinfo (username/password) is deliberately omitted from diagnostics.
    query_pairs: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.casefold()
        if any(token in lowered for token in _SENSITIVE_QUERY_TOKENS):
            value = "***"
        query_pairs.append((key, value))
    query = urlencode(query_pairs, doseq=True).replace("%2A", "*")
    path = _BOT_TOKEN_PATH_PATTERN.sub(r"\1***", parts.path)
    return urlunsplit((parts.scheme, netloc, path, query, ""))


def sanitize_diagnostic_text(
    value: object,
    *,
    secrets: Sequence[str] = (),
    max_length: int | None = 1000,
) -> str:
    """Redact secrets, credentials, and URLs from diagnostic text and truncate it."""

    text = str(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = _AUTH_HEADER_PATTERN.sub(r"\1***", text)
    text = _SECRET_ASSIGNMENT_PATTERN.sub(r"\1***", text)
    text = _URL_PATTERN.sub(lambda match: redact_url(match.group(0)), text)
    text = _TELEGRAM_TOKEN_INLINE_PATTERN.sub("bot***", text)
    if max_length is not None and len(text) > max_length:
        return f"{text[:max_length].rstrip()}… [truncated; {len(text)} chars total]"
    return text


def safe_base_url(url: object) -> str:
    """Alias used by the OpenCode client for safe target instance diagnostics."""

    return redact_url(url)


def format_exception_summary(exc: BaseException, *, secrets: Sequence[str] = ()) -> str:
    """Return ``ClassName: sanitized message`` with no traceback."""

    detail = sanitize_diagnostic_text(str(exc), secrets=secrets)
    excerpt = getattr(exc, "response_excerpt", None)
    if isinstance(excerpt, str) and excerpt and excerpt not in detail:
        safe_excerpt = sanitize_diagnostic_text(excerpt, secrets=secrets, max_length=500)
        detail += f" [response excerpt: {safe_excerpt}]"
    return f"{type(exc).__name__}: {detail}"


class RedactingLogFilter(logging.Filter):
    """Sanitize log messages and tracebacks before any handler emits them."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self.secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = sanitize_diagnostic_text(
            message,
            secrets=self.secrets,
            max_length=None,
        )
        record.args = ()
        if record.exc_info:
            exc_type, exc, traceback_obj = record.exc_info
            if exc is not None:
                formatted = "".join(traceback.format_exception(exc_type, exc, traceback_obj))
            else:
                formatted = "<exception details unavailable>\n"
            record.exc_text = sanitize_diagnostic_text(
                formatted,
                secrets=self.secrets,
                max_length=None,
            )
            record.exc_info = None
        if record.stack_info:
            record.stack_info = sanitize_diagnostic_text(
                record.stack_info,
                secrets=self.secrets,
                max_length=None,
            )
        return True


def install_log_redaction(
    secrets: Sequence[str] = (),
    *,
    logger_names: Sequence[str] = ("httpx", "httpcore", "telegram", "telegram.ext"),
) -> RedactingLogFilter:
    """Install a pre-emission redaction filter on HTTP/Telegram loggers and root handlers."""

    log_filter = RedactingLogFilter(secrets)
    for name in logger_names:
        logger = logging.getLogger(name)
        for existing in list(logger.filters):
            if isinstance(existing, RedactingLogFilter):
                logger.removeFilter(existing)
        logger.addFilter(log_filter)
    root_logger = logging.getLogger()
    for existing in list(root_logger.filters):
        if isinstance(existing, RedactingLogFilter):
            root_logger.removeFilter(existing)
    root_logger.addFilter(log_filter)
    for handler in root_logger.handlers:
        for existing in list(handler.filters):
            if isinstance(existing, RedactingLogFilter):
                handler.removeFilter(existing)
        handler.addFilter(log_filter)
    return log_filter


def format_error_for_user(
    title: str,
    exc: BaseException,
    *,
    project_id: str | None = None,
    session_id: str | None = None,
    operation: str | None = None,
    secrets: Sequence[str] = (),
    diagnostic_ref: str | None = None,
) -> str:
    """Build a readable, secret-safe multi-line error reply for Telegram.

    Returns plain text; callers rendering Telegram HTML must escape it.
    """

    from telegram_supervisor.opencode_errors import (
        OpenCodeConnectionError,
        OpenCodeError,
        OpenCodeHTTPError,
        OpenCodeProtocolError,
        OpenCodeTimeoutError,
    )

    lines: list[str] = [f"❌ {title}"]
    if project_id:
        lines.append(f"Project: {project_id}")
    if session_id:
        lines.append(f"Session: {session_id}")
    stage = getattr(exc, "stage", None) or operation
    if stage:
        lines.append(f"Stage: {stage}")

    base_url = getattr(exc, "base_url", None)
    if base_url:
        lines.append(f"Target instance: {redact_url(base_url)}")
    method = getattr(exc, "method", None)
    path = getattr(exc, "path", None)
    exc_operation = getattr(exc, "operation", None)
    endpoint: str | None = None
    if method and path:
        endpoint = f"{method} {path}"
    elif isinstance(exc_operation, str):
        endpoint = exc_operation
    if endpoint:
        safe_endpoint = sanitize_diagnostic_text(endpoint, secrets=secrets, max_length=300)
        lines.append(f"Endpoint: {safe_endpoint}")

    lines.append("")
    if isinstance(exc, OpenCodeHTTPError):
        status_line = f"HTTP status: {exc.status_code}"
        if exc.tag:
            status_line += f" ({exc.tag})"
        lines.append(f"OpenCode returned {status_line}.")
        if exc.status_code == 401:
            lines.append("The OpenCode instance rejected authentication.")
        elif exc.status_code == 403:
            lines.append("The OpenCode instance denied access to this operation.")
        elif exc.status_code == 404:
            lines.append("The requested OpenCode resource or session was not found.")
        elif exc.status_code >= 500:
            lines.append("The OpenCode instance reported a server-side error.")
    elif isinstance(exc, OpenCodeTimeoutError):
        timeout = getattr(exc, "timeout_seconds", None)
        category = getattr(exc, "category", None) or "request timeout"
        timeout_text = f" after {timeout:g}s" if isinstance(timeout, (int, float)) else ""
        lines.append(f"The OpenCode request timed out{timeout_text} ({category}).")
    elif isinstance(exc, OpenCodeConnectionError):
        category = getattr(exc, "category", None) or "connection failed"
        lines.append(f"Could not connect to the OpenCode instance: {category}.")
    elif isinstance(exc, OpenCodeProtocolError):
        lines.append("OpenCode returned a response that could not be parsed or validated.")
    elif isinstance(exc, OpenCodeError):
        lines.append("The OpenCode request failed.")
    else:
        lines.append("An unexpected error occurred while processing the request.")

    message = getattr(exc, "message", None)
    if isinstance(exc, OpenCodeHTTPError) and isinstance(message, str) and message:
        lines.append(
            "Message: " + sanitize_diagnostic_text(message, secrets=secrets, max_length=500)
        )
    cause_type = getattr(exc, "cause_type", None)
    cause_message = getattr(exc, "cause_message", None)
    if cause_type or cause_message:
        cause_parts = [str(part) for part in (cause_type, cause_message) if part]
        lines.append(
            "Underlying error: "
            + sanitize_diagnostic_text(": ".join(cause_parts), secrets=secrets, max_length=500)
        )
    if isinstance(exc, OpenCodeProtocolError):
        detail = sanitize_diagnostic_text(str(exc), secrets=secrets, max_length=700)
        if detail:
            lines.append(f"Details: {detail}")
    response_excerpt = getattr(exc, "response_excerpt", None)
    if response_excerpt:
        lines.append(
            "Response excerpt: "
            + sanitize_diagnostic_text(response_excerpt, secrets=secrets, max_length=500)
        )
    retried = getattr(exc, "retried", None)
    if retried is not None:
        lines.append(f"Request retried: {'yes' if retried else 'no'}")

    advice = _error_advice(exc, project_id=project_id)
    if advice:
        lines.append("")
        lines.append(advice)
    if diagnostic_ref:
        lines.append("")
        lines.append(f"Diagnostic reference: {diagnostic_ref}")
    return "\n".join(lines)


def _error_advice(exc: BaseException, *, project_id: str | None) -> str | None:
    from telegram_supervisor.opencode_errors import (
        OpenCodeConnectionError,
        OpenCodeHTTPError,
        OpenCodeProtocolError,
        OpenCodeTimeoutError,
    )

    target = f"the {project_id} OpenCode instance" if project_id else "the OpenCode instance"
    if isinstance(exc, OpenCodeHTTPError):
        if exc.status_code == 401:
            return f"Check the configured OpenCode username/password for {target}."
        if exc.status_code == 403:
            return f"Check the OpenCode permissions/authorization for {target}."
        if exc.status_code == 404:
            return "Check that the selected project/session still exists on OpenCode."
        if exc.status_code >= 500:
            return f"Check the logs of {target}; it returned a server error."
        return "Check the Supervisor logs for the OpenCode error response."
    if isinstance(exc, OpenCodeTimeoutError):
        return (
            "Check network latency/reachability and the configured "
            "request_timeout_seconds for this project."
        )
    if isinstance(exc, OpenCodeConnectionError):
        category = (getattr(exc, "category", None) or "").casefold()
        if "dns" in category:
            return f"Check the configured hostname and DNS/network reachability for {target}."
        if "refused" in category:
            return f"Check that {target} is running and reachable."
        if "tls" in category or "certificate" in category:
            return f"Check the TLS certificate/configuration for {target}."
        return f"Check that {target} is running and reachable."
    if isinstance(exc, OpenCodeProtocolError):
        return "Check compatibility with the targeted OpenCode 2.6.7 API and the Supervisor logs."
    return "Check the Supervisor logs for diagnostic details."


def format_failure_advice(error_text: str, *, project_id: str | None = None) -> str | None:
    """Derive user advice from an already stored task failure diagnostic string."""

    lowered = error_text.casefold()
    target = f"the {project_id} OpenCode instance" if project_id else "the OpenCode instance"
    if "connection refused" in lowered:
        return f"Check that {target} is running and reachable."
    if "dns" in lowered or "name resolution" in lowered or "getaddrinfo" in lowered:
        return f"Check the configured OpenCode hostname and DNS/network reachability for {target}."
    if "timed out" in lowered or "timeout" in lowered:
        return (
            "Check network reachability and the configured request_timeout_seconds "
            "for this project."
        )
    if "http 401" in lowered or "authentication failed" in lowered:
        return f"Check the configured OpenCode username/password for {target}."
    if "http 403" in lowered or "access denied" in lowered:
        return f"Check OpenCode authorization/permissions for {target}."
    if "http 5" in lowered:
        return f"Check the logs of {target}; it returned a server error."
    if "protocolerror" in lowered or "malformed" in lowered:
        return "Check compatibility with the targeted OpenCode 2.6.7 API and the Supervisor logs."
    if "connection" in lowered:
        return f"Check that {target} is running and reachable."
    return "Review the details above and the Supervisor logs."


def sanitize_mapping_excerpt(
    value: Mapping[str, object],
    *,
    secrets: Sequence[str] = (),
    max_length: int = 500,
) -> str:
    """Format a response body for diagnostic excerpts without exposing secrets."""

    try:
        raw = str(dict(value))
    except Exception:
        raw = f"<{type(value).__name__}>"
    return sanitize_diagnostic_text(raw, secrets=secrets, max_length=max_length)
