"""Markdown -> Telegram HTML rendering and message splitting.

Telegram supports a small HTML dialect.  Free models emit normal Markdown,
so we convert the handful of constructs that matter (code, bold, italic,
links, headings) and escape everything else.
"""

from __future__ import annotations

import re

_FENCE = re.compile(r"```([A-Za-z0-9_+\-.#]*)[ \t]*\r?\n?(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", re.DOTALL)
_ITALIC = re.compile(r"(?<![\*\w])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\*\w])")
_STRIKE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_TAG = re.compile(r"<[^>]+>")


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline(text: str) -> str:
    out = escape_html(text)
    out = _INLINE_CODE.sub(r"<code>\1</code>", out)
    out = _BOLD.sub(r"<b>\1</b>", out)
    out = _STRIKE.sub(r"<s>\1</s>", out)
    out = _ITALIC.sub(r"<i>\1</i>", out)
    out = _HEADING.sub(r"<b>\1</b>", out)
    out = _LINK.sub(r'<a href="\2">\1</a>', out)
    return out


def to_html(text: str) -> str:
    """Convert a Markdown-ish model answer into Telegram-safe HTML."""
    if not text:
        return ""
    parts: list[str] = []
    pos = 0
    for match in _FENCE.finditer(text):
        parts.append(_inline(text[pos : match.start()]))
        lang = match.group(1).strip()
        body = escape_html(match.group(2).rstrip("\n"))
        attr = f' class="language-{escape_html(lang)}"' if lang else ""
        parts.append(f"<pre><code{attr}>{body}</code></pre>")
        pos = match.end()
    parts.append(_inline(text[pos:]))
    return "".join(parts)


def strip_tags(text: str) -> str:
    """Best-effort plain text for the fallback path when HTML is rejected."""
    return _TAG.sub("", text)


def split_text(text: str, limit: int = 3000) -> list[str]:
    """Split text on line boundaries, keeping each chunk under ``limit``."""
    if len(text) <= limit:
        return [text] if text else [""]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if current and len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks or [text[:limit]]


def balance_fences(chunks: list[str]) -> list[str]:
    """Re-open a Markdown code fence that spans two message chunks."""
    result: list[str] = []
    inside = False
    for chunk in chunks:
        if inside:
            chunk = "```\n" + chunk
        if chunk.count("```") % 2 == 1:
            chunk = chunk.rstrip("\n") + "\n```"
            inside = True
        else:
            inside = False
        result.append(chunk)
    return result


def prepare_messages(text: str, limit: int = 3000) -> list[str]:
    """Markdown -> list of HTML chunks, each safe to send to Telegram."""
    chunks = balance_fences(split_text(text, limit))
    return [to_html(chunk) for chunk in chunks]
