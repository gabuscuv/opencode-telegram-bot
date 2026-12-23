"""HTML escaping and Telegram-safe message splitting helpers."""

from __future__ import annotations

import html
import re

TELEGRAM_MESSAGE_LIMIT = 4096

_TOKEN_PATTERN = re.compile(r"<[^>]*>|&[A-Za-z0-9#]+;|[\s\S]")
_TAG_NAME_PATTERN = re.compile(r"^</?\s*([A-Za-z][A-Za-z0-9-]*)")
_VOID_TAGS = frozenset({"br", "hr"})


def escape_html(text: str) -> str:
    """Escape user- or agent-generated text for Telegram HTML parse mode."""

    return html.escape(str(text), quote=False)


def _tag_name(tag: str) -> str | None:
    match = _TAG_NAME_PATTERN.match(tag)
    return match.group(1).lower() if match else None


def _stack_after_token(
    stack: list[tuple[str, str]],
    token: str,
) -> list[tuple[str, str]]:
    if not (token.startswith("<") and token.endswith(">")):
        return stack
    name = _tag_name(token)
    if name is None:
        return stack
    if token.startswith("</"):
        for index in range(len(stack) - 1, -1, -1):
            if stack[index][0] == name:
                return stack[:index] + stack[index + 1 :]
        return stack
    if token.endswith("/>") or name in _VOID_TAGS:
        return stack
    return [*stack, (name, token)]


def split_telegram_messages(
    text: str,
    *,
    max_length: int = TELEGRAM_MESSAGE_LIMIT,
) -> list[str]:
    """Split an HTML Telegram message into chunks no longer than ``max_length``.

    The tokenizer keeps tags and HTML entities atomic and closes/re-opens tags
    that span chunk boundaries. Formatters also keep tags balanced per line,
    so normal section boundaries remain convenient split points.
    """

    if max_length <= 0:
        raise ValueError("max_length must be positive")
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    stack: list[tuple[str, str]] = []
    current: list[str] = []
    current_len = 0
    has_body = False

    def closing_suffix(active: list[tuple[str, str]]) -> str:
        return "".join(f"</{name}>" for name, _tag in reversed(active))

    def ensure_prefix() -> None:
        nonlocal current_len
        if not current and stack:
            prefix = "".join(tag for _name, tag in stack)
            current.append(prefix)
            current_len = len(prefix)

    def flush() -> None:
        nonlocal current, current_len, has_body
        if not current or not has_body:
            return
        chunks.append("".join(current) + closing_suffix(stack))
        current = []
        current_len = 0
        has_body = False

    for token in _TOKEN_PATTERN.findall(text):
        ensure_prefix()
        next_stack = _stack_after_token(stack, token)
        projected = current_len + len(token) + len(closing_suffix(next_stack))
        if projected > max_length and has_body:
            flush()
            ensure_prefix()
        current.append(token)
        current_len += len(token)
        has_body = True
        stack = next_stack

    if current and has_body:
        chunks.append("".join(current) + closing_suffix(stack))
    return chunks or [text]
