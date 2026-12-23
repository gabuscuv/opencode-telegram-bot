"""Central Telegram HTML escaping, rendering, validation, and message splitting."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

TELEGRAM_MESSAGE_LIMIT = 4096

_TOKEN_PATTERN = re.compile(r"<[^>]*>|&(?:[A-Za-z][A-Za-z0-9]+|#[0-9]+|#x[0-9A-Fa-f]+);|[\s\S]")
_TAG_NAME_PATTERN = re.compile(r"^</?\s*([A-Za-z][A-Za-z0-9-]*)")
_BARE_AMPERSAND_PATTERN = re.compile(r"&(?![A-Za-z][A-Za-z0-9]+;|#[0-9]+;|#x[0-9A-Fa-f]+;)")
_VOID_TAGS = frozenset({"br", "hr"})

# Telegram Bot API HTML subset.
SUPPORTED_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "span",
        "a",
        "code",
        "pre",
        "blockquote",
        "tg-spoiler",
    }
)


class TelegramFormattingError(ValueError):
    """Raised when generated Telegram HTML is not valid for the supported subset."""


def escape_html(text: object) -> str:
    """Escape untrusted/dynamic text for Telegram HTML parse mode."""

    return html.escape(str(text), quote=False)


def bold(text: object) -> str:
    return f"<b>{escape_html(text)}</b>"


def italic(text: object) -> str:
    return f"<i>{escape_html(text)}</i>"


def underline(text: object) -> str:
    return f"<u>{escape_html(text)}</u>"


def strikethrough(text: object) -> str:
    return f"<s>{escape_html(text)}</s>"


def code(text: object) -> str:
    return f"<code>{escape_html(text)}</code>"


def pre(text: object) -> str:
    return f"<pre>{escape_html(text)}</pre>"


def blockquote(text: object) -> str:
    return f"<blockquote>{escape_html(text)}</blockquote>"


def link(label: object, url: str) -> str:
    """Build a safe Telegram HTML link after validating the URL scheme."""

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise TelegramFormattingError("Invalid link URL") from exc
    if parsed.scheme not in {"http", "https", "tg"}:
        raise TelegramFormattingError(f"Unsupported link URL scheme: {parsed.scheme or 'none'}")
    safe_url = html.escape(url, quote=True)
    return f'<a href="{safe_url}">{escape_html(label)}</a>'


def escape_telegram_html(text: object) -> str:
    """Alias for escape_html kept for call-site clarity."""

    return escape_html(text)


class _TelegramHTMLValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def _validate_attributes(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        attr_names = [name.lower() for name, _value in attrs]
        if len(set(attr_names)) != len(attr_names):
            raise TelegramFormattingError(f"Duplicate attribute on <{tag}>")
        if tag == "a":
            if attr_names != ["href"]:
                raise TelegramFormattingError(
                    "Telegram <a> tag requires exactly one href attribute"
                )
            href = attrs[0][1] or ""
            try:
                scheme = urlsplit(href).scheme
            except ValueError as exc:
                raise TelegramFormattingError("Invalid href URL in <a> tag") from exc
            if scheme.lower() not in {"http", "https", "tg", "mailto"}:
                raise TelegramFormattingError(
                    f"Unsupported href scheme in <a> tag: {scheme or 'none'}"
                )
            return
        if tag == "span":
            if len(attrs) == 1 and attrs[0][0].lower() == "class" and attrs[0][1] == "tg-spoiler":
                return
            raise TelegramFormattingError('Telegram <span> tag only supports class="tg-spoiler"')
        if tag == "code":
            if not attrs:
                return
            if (
                len(attrs) == 1
                and attrs[0][0].lower() == "class"
                and (attrs[0][1] or "").startswith("language-")
            ):
                return
            raise TelegramFormattingError(
                "Telegram <code> tag only supports an optional language-* class"
            )
        if tag == "blockquote":
            if not attrs:
                return
            if len(attrs) == 1 and attrs[0][0].lower() == "expandable":
                return
            raise TelegramFormattingError(
                "Telegram <blockquote> tag only supports the optional expandable attribute"
            )
        if attrs:
            raise TelegramFormattingError(f"Tag <{tag}> does not support attributes")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        if normalized not in SUPPORTED_TAGS:
            raise TelegramFormattingError(f"Unsupported Telegram HTML tag <{normalized}>")
        self._validate_attributes(normalized, attrs)
        if normalized not in _VOID_TAGS:
            self.stack.append(normalized)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        if normalized not in SUPPORTED_TAGS:
            raise TelegramFormattingError(f"Unsupported Telegram HTML tag <{normalized}>")
        self._validate_attributes(normalized, attrs)

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if normalized not in SUPPORTED_TAGS:
            raise TelegramFormattingError(f"Unsupported Telegram HTML closing tag </{normalized}>")
        if not self.stack or self.stack[-1] != normalized:
            opened = self.stack[-1] if self.stack else "none"
            raise TelegramFormattingError(
                f"Mismatched Telegram HTML closing tag </{normalized}> (open: {opened})"
            )
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "<" in data:
            raise TelegramFormattingError("Unescaped '<' in Telegram HTML text")
        if "&" in data:
            raise TelegramFormattingError("Unescaped '&' in Telegram HTML text")

    def handle_entityref(self, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]+", name):
            raise TelegramFormattingError(f"Invalid HTML entity &{name};")

    def handle_charref(self, name: str) -> None:
        if not re.fullmatch(r"(?:[0-9]+|x[0-9A-Fa-f]+)", name):
            raise TelegramFormattingError(f"Invalid numeric HTML entity &# {name};")


def validate_telegram_html(text: str) -> None:
    """Validate that ``text`` is independently valid Telegram Bot API HTML."""

    bare_ampersand = _BARE_AMPERSAND_PATTERN.search(text)
    if bare_ampersand is not None:
        offset = bare_ampersand.start()
        raise TelegramFormattingError(f"Unescaped '&' in Telegram HTML at offset {offset}")
    validator = _TelegramHTMLValidator()
    try:
        validator.feed(text)
        validator.close()
    except TelegramFormattingError:
        raise
    except Exception as exc:  # pragma: no cover - defensive for parser internals
        raise TelegramFormattingError(f"Invalid Telegram HTML: {exc}") from exc
    if validator.stack:
        raise TelegramFormattingError(
            "Unclosed Telegram HTML tag(s): " + ", ".join(validator.stack)
        )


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
    """Split HTML text into chunks no longer than ``max_length``.

    Tags and HTML entities are kept atomic. Tags spanning a chunk boundary are
    closed at the end of one chunk and re-opened at the start of the next so
    every chunk is independently valid Telegram HTML.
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


def render_telegram_chunks(
    text: str,
    *,
    max_length: int = TELEGRAM_MESSAGE_LIMIT,
) -> list[str]:
    """Split a rendered Telegram message and validate every chunk independently."""

    chunks = [chunk for chunk in split_telegram_messages(text, max_length=max_length) if chunk]
    for index, chunk in enumerate(chunks, start=1):
        try:
            validate_telegram_html(chunk)
        except TelegramFormattingError as exc:
            raise TelegramFormattingError(
                f"Rendered Telegram chunk {index}/{len(chunks)} is invalid: {exc}"
            ) from exc
    return chunks
