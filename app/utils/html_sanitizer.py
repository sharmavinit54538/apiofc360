"""HTML sanitization and rich-text helpers for tenant announcements."""

from __future__ import annotations

from html import escape, unescape
from html.parser import HTMLParser
import re
from urllib.parse import urlparse

_ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "br",
        "hr",
        "strong",
        "b",
        "em",
        "i",
        "u",
        "s",
        "del",
        "ul",
        "ol",
        "li",
        "blockquote",
        "pre",
        "code",
        "h1",
        "h2",
        "h3",
        "h4",
        "a",
        "span",
        "div",
    }
)

_VOID_TAGS: frozenset[str] = frozenset({"br", "hr"})
_DROP_WITH_CONTENT_TAGS: frozenset[str] = frozenset(
    {"script", "style", "iframe", "object", "embed", "svg", "math", "noscript", "template"}
)
_BLOCK_BOUNDARY_TAGS: frozenset[str] = frozenset(
    {"p", "div", "li", "h1", "h2", "h3", "h4", "blockquote", "pre", "tr"}
)
_ALLOWED_LINK_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto"})
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def _is_safe_url(raw_href: str | None) -> str | None:
    if not raw_href:
        return None
    cleaned = unescape(raw_href).strip()
    # Strip control characters and ASCII whitespace inside schemes like "java\tscript:"
    normalized_scheme_probe = re.sub(r"[\x00-\x20]+", "", cleaned)
    if not normalized_scheme_probe:
        return None
    if normalized_scheme_probe.startswith(("/", "#")):
        return cleaned
    parsed = urlparse(normalized_scheme_probe)
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        # Reject ambiguous scheme-less dangerous strings, allow relative paths without ':'
        if ":" in normalized_scheme_probe.split("/", 1)[0]:
            return None
        return cleaned
    if scheme not in _ALLOWED_LINK_SCHEMES:
        return None
    return cleaned


class _AllowlistHTMLSanitizer(HTMLParser):
    """Strict allowlist HTML sanitizer preserving safe rich-text structure and Unicode."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._open_stack: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _DROP_WITH_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or t not in _ALLOWED_TAGS:
            return

        if t == "a":
            href: str | None = None
            for attr_name, attr_val in attrs:
                if attr_name.lower() == "href":
                    href = _is_safe_url(attr_val)
                    break
            if href:
                safe_href = escape(href, quote=True)
                self._parts.append(
                    f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer">'
                )
            else:
                self._parts.append("<a>")
            self._open_stack.append("a")
            return

        if t in _VOID_TAGS:
            self._parts.append(f"<{t}>")
            return

        self._parts.append(f"<{t}>")
        self._open_stack.append(t)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            return
        if t in _VOID_TAGS:
            self._parts.append(f"<{t}>")
        elif t in _ALLOWED_TAGS:
            self.handle_starttag(t, attrs)
            self.handle_endtag(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_WITH_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0 or t not in _ALLOWED_TAGS or t in _VOID_TAGS:
            return
        if t not in self._open_stack:
            return
        while self._open_stack:
            top = self._open_stack.pop()
            self._parts.append(f"</{top}>")
            if top == t:
                break

    def handle_data(self, data: str) -> None:
        if self._drop_depth > 0:
            return
        self._parts.append(escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        decoded = unescape(f"&{name};")
        self._parts.append(escape(decoded, quote=False))

    def handle_charref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        decoded = unescape(f"&#{name};")
        self._parts.append(escape(decoded, quote=False))

    def handle_comment(self, data: str) -> None:
        # Strip HTML comments defensively
        return

    def get_html(self) -> str:
        while self._open_stack:
            self._parts.append(f"</{self._open_stack.pop()}>")
        return "".join(self._parts).strip()


class _PlainTextExtractor(HTMLParser):
    """Extract clean readable plain text from rich HTML without merging adjacent blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _DROP_WITH_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth == 0 and t == "br":
            self._chunks.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._drop_depth == 0 and tag.lower() in {"br", "hr"}:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_WITH_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth == 0 and t in _BLOCK_BOUNDARY_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks).replace("\xa0", " ")
        raw = _ZERO_WIDTH_RE.sub("", raw)
        return re.sub(r"\s+", " ", raw).strip()


def sanitize_announcement_html(raw_html: str) -> str:
    """Sanitize announcement HTML/rich text while preserving safe formatting and Unicode text."""
    text = (raw_html or "").strip()
    if not text:
        return ""
    parser = _AllowlistHTMLSanitizer()
    parser.feed(text)
    parser.close()
    return parser.get_html()


def html_to_plain_text(raw_html: str) -> str:
    """Convert rich-text announcement HTML into trimmed plain text."""
    text = (raw_html or "").strip()
    if not text:
        return ""
    parser = _PlainTextExtractor()
    parser.feed(text)
    parser.close()
    return parser.get_text()


def is_blank_rich_text(raw_html: str | None) -> bool:
    """Return True if rich HTML/plain content contains no visible non-whitespace characters."""
    if raw_html is None:
        return True
    return len(html_to_plain_text(raw_html)) == 0
