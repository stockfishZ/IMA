"""Strip Markdown, code, URLs and tables so only conversational prose is spoken."""

from __future__ import annotations

import re

_FENCE_OPEN = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_SPICE_DIRECTIVE = re.compile(
    r"^\s*\.(param|params|ac|dc|tran|op|noise|tf|four|step|meas|measure|model|subckt|ends|end|include|inc|lib|"
    r"func|global|ic|nodeset|options|option|temp|save|probe|backanno|wave|savebias)\b.*$",
    re.IGNORECASE,
)
_TABLE_LINE = re.compile(r"^\s*\|.*$|^\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_HRULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+(?!\[)")
_QUOTE_MARKER = re.compile(r"^\s*(?:>\s?)+")

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"(?:https?://|ftp://|www\.)[^\s<>()\[\]]+", re.IGNORECASE)
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/µμΩ%]{0,23}$")
_BOLD_ITALIC = re.compile(
    r"(\*{1,3})(?=\S)(.+?)(?<=\S)\1|(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\3(?!\w)"
)
_STRAY_MARKUP = re.compile(r"(\*{2,}|~~|\|)")
_ARROW = re.compile(r"\s*(?:→|⟶|⇒|-{1,2}>|=>)\s*")
_SPACES = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:!?])")
_TERMINAL = (".", "!", "?", ":", ";", "…")


def _inline_code_to_speech(match: re.Match[str]) -> str:
    """Keep trivially pronounceable identifiers (R2, 47k); drop directives and code."""
    body = match.group(2).strip()
    if body.startswith(".") or not _SIMPLE_IDENTIFIER.match(body):
        return ""
    return body


def _strip_fenced_blocks(lines: list[str]) -> list[str]:
    kept: list[str] = []
    fence: str | None = None
    for line in lines:
        if fence is None:
            opened = _FENCE_OPEN.match(line)
            if opened:
                fence = opened.group(1)
                continue
            kept.append(line)
        else:
            stripped = line.strip()
            if stripped.startswith(fence[0] * len(fence)) and set(stripped) == {fence[0]}:
                fence = None
    return kept  # an unclosed fence drops everything after it


def _ensure_sentence_end(text: str) -> str:
    return text if text.endswith(_TERMINAL) else text + "."


def filter_for_speech(markdown_text: str) -> str:
    """Return the speakable prose subset of a Markdown answer.

    Removes fenced code, SPICE directives, inline code spans, URLs, tables,
    HTML and Markdown syntax; speaks ``→`` as "to"; collapses whitespace.
    The input string is never modified (the HUD keeps the full Markdown).
    """
    if not markdown_text or not markdown_text.strip():
        return ""

    lines = _strip_fenced_blocks(markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))

    sentences: list[str] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            sentences.append(_SPACES.sub(" ", " ".join(paragraph)).strip())
            paragraph.clear()

    for raw in lines:
        if not raw.strip():
            flush()
            continue
        if _SPICE_DIRECTIVE.match(raw) or _TABLE_LINE.match(raw) or _HRULE.match(raw):
            flush()
            continue

        is_block = bool(_QUOTE_MARKER.match(raw))
        line = _QUOTE_MARKER.sub("", raw)
        heading = _HEADING.match(line)
        if heading:
            line, is_block = heading.group(1), True
        elif _LIST_MARKER.match(line):
            line, is_block = _LIST_MARKER.sub("", line, count=1), True

        line = _IMAGE.sub("", line)
        line = _LINK.sub(r"\1", line)
        line = _URL.sub("", line)
        line = _HTML_TAG.sub("", line)
        line = _INLINE_CODE.sub(_inline_code_to_speech, line)
        line = _BOLD_ITALIC.sub(lambda m: m.group(2) or m.group(4), line)
        line = _STRAY_MARKUP.sub("", line)
        line = _ARROW.sub(" to ", line)
        line = _SPACES.sub(" ", line).strip()
        line = _SPACE_BEFORE_PUNCT.sub(r"\1", line)
        if not line or not re.search(r"\w", line):
            continue

        if is_block:
            flush()
            sentences.append(_ensure_sentence_end(line))
        else:
            paragraph.append(line)

    flush()
    return _SPACES.sub(" ", " ".join(s for s in sentences if s)).strip()
