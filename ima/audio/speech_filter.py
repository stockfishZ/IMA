"""Strip Markdown, code, URLs and tables so only conversational prose is spoken."""

from __future__ import annotations

import re

from ima.formatting import convert_math_for_speech
from ima.rust_bridge import rust_module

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
_HTML_TAG = re.compile(
    r"</?(?:a|b|blockquote|br|code|del|div|em|h[1-6]|hr|i|img|ins|kbd|li|mark|ol|p|pre|q|s|small|span|strong|sub|sup|table|tbody|td|th|thead|tr|u|ul)\b[^>]*>",
    re.IGNORECASE,
)
_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/µμΩ%]{0,23}$")
_BOLD_ITALIC = re.compile(
    r"(\*{1,3})(?=\S)(.+?)(?<=\S)\1|(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\3(?!\w)"
)
_STRAY_MARKUP = re.compile(r"(\$\$|\*{1,}|~~|\||\\[()\[\]])")
_TRAILING_MATH_OPEN = re.compile(r"(?<!\\)(?:\$\$|\\[()\[\]]|\$)\s*$")
_ESCAPED_DOLLAR = re.compile(r"\\\$")
_ESCAPED_DOLLAR_SENTINEL = "\x00DOLLAR\x00"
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
                marker = opened.group(1)
                rest = line.strip()[len(marker):]
                # Single-line fenced snippet like ```code``` should not open a multi-line fence.
                if rest.endswith(marker) and len(rest) >= len(marker):
                    continue
                fence = marker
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
    # Convert LaTeX math spans (including multi-line display math) before line stripping;
    # inline code spans stay untouched inside convert_math_for_speech.
    math_converted = convert_math_for_speech("\n".join(lines))
    rs = rust_module()
    if rs is not None:
        return rs.filter_for_speech_core(math_converted)
    # Preserve escaped \$ as literal '$' without letting stray-opener cleanup drop it.
    math_converted = _ESCAPED_DOLLAR.sub(_ESCAPED_DOLLAR_SENTINEL, math_converted)
    lines = math_converted.split("\n")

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
        line = _TRAILING_MATH_OPEN.sub("", line)
        line = _STRAY_MARKUP.sub("", line)
        line = line.replace(_ESCAPED_DOLLAR_SENTINEL, "$")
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


_ABBREVS = frozenset(
    {
        "mr.",
        "mrs.",
        "ms.",
        "dr.",
        "prof.",
        "sr.",
        "jr.",
        "st.",
        "vs.",
        "etc.",
        "e.g.",
        "i.e.",
        "fig.",
        "no.",
        "inc.",
        "ltd.",
        "approx.",
    }
)
_DANGLING_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "to",
        "of",
        "in",
        "for",
        "and",
        "or",
        "but",
        "with",
        "on",
        "at",
        "my",
        "your",
        "our",
        "his",
        "her",
        "their",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "that",
        "this",
        "these",
        "those",
        "which",
        "who",
        "if",
        "so",
        "as",
        "by",
        "from",
        "into",
        "about",
        "not",
    }
)
_PENDING_FENCE_HOLD = re.compile(r"^\s{0,3}(?:`{1,2}$|~{1,2}$|`{3,}|~{3,})")
_PENDING_NONPROSE_HOLD = re.compile(r"^\s*(?:\||\.[A-Za-z]*$|\$\$|\$$|\\[\[(]?$)|^\s{0,3}[-*_]+\s*$")
_MATH_HOLD_SIGNAL = frozenset("\\^_{}=+×±<>≤≥≈≠÷·")
_SENTENCE_BOUNDARY = re.compile(r"([.!?…])(\s+)")
_CLAUSE_BOUNDARY = re.compile(r"(?:,|;|:|\s—|\s–|\s-)(\s+)")
_WORD_SPACE_BOUNDARY = re.compile(r"\S+\s+")
_INITIALISM_BEFORE_DOT = re.compile(r"(?:^|\s|\.)[A-Za-z]\.$")
_NUMBERED_LIST_DOT = re.compile(r"(?:^|\n)\s*\d+\.$")
_ABBREV_BEFORE_DOT = re.compile(r"([A-Za-z.]+)\.$")


def _is_safe_split_prefix(prefix: str) -> bool:
    """Return True if ``prefix`` does not leave unclosed inline Markdown, math, or URLs."""
    rs = rust_module()
    if rs is not None:
        return rs.is_safe_split_prefix(prefix)
    in_code = False
    code_tick_len = 0
    in_math: str | None = None
    math_start = -1
    bold_count = 0
    bracket_depth = 0
    paren_after_bracket = 0
    i = 0

    # Strip leading list markers (* ) so a bullet isn't miscounted as emphasis.
    cleaned_lines = [_LIST_MARKER.sub("", ln, count=1) for ln in prefix.split("\n")]
    scan = "\n".join(cleaned_lines)
    n = len(scan)

    while i < n:
        ch = scan[i]
        if not in_code:
            pair = scan[i : i + 2]
            if in_math == "\\(" and pair == "\\)":
                in_math = None
                math_start = -1
                i += 2
                continue
            if in_math == "\\[" and pair == "\\]":
                in_math = None
                math_start = -1
                i += 2
                continue
            if in_math is None and pair in ("\\(", "\\["):
                in_math = pair
                math_start = i + 2
                i += 2
                continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`" and in_math is None:
            j = i
            while j < n and scan[j] == "`":
                j += 1
            run_len = j - i
            if not in_code:
                in_code = True
                code_tick_len = run_len
            elif run_len == code_tick_len:
                in_code = False
                code_tick_len = 0
            i = j
            continue
        if in_code:
            i += 1
            continue
        if scan[i : i + 2] == "$$":
            if in_math == "$$":
                in_math = None
                math_start = -1
            elif in_math is None:
                in_math = "$$"
                math_start = i + 2
            i += 2
            continue
        if ch == "$" and in_math in (None, "$"):
            if in_math == "$":
                in_math = None
                math_start = -1
            elif i + 1 < n and not scan[i + 1].isspace() and scan[i + 1] != "$":
                in_math = "$"
                math_start = i + 1
            i += 1
            continue
        if in_math is not None:
            i += 1
            continue
        if ch == "*" and i + 1 < n and scan[i + 1] == "*":
            bold_count += 1
            i += 2
            continue
        if ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            if i + 1 < n and scan[i + 1] == "(":
                paren_after_bracket += 1
                i += 2
                continue
        elif ch == ")" and paren_after_bracket > 0:
            paren_after_bracket -= 1
        i += 1

    if in_math in ("$$", "\\(", "\\["):
        return False
    if in_math == "$":
        inner = scan[math_start:]
        # Hold unclosed `$...` when it looks like math or an in-progress formula token;
        # don't hold forever on plain currency like "$5, so we...".
        if any(c in _MATH_HOLD_SIGNAL for c in inner) or not any(c.isspace() for c in inner):
            return False

    return (not in_code) and (bold_count % 2 == 0) and bracket_depth == 0 and paren_after_bracket == 0


def _is_real_sentence_end(text: str, punct_idx: int, punct: str) -> bool:
    if punct != ".":
        return True
    before = text[: punct_idx + 1]
    if len(before) >= 2 and before[-2] == ".":
        # Ellipsis ("... "): only accept final dot if followed by whitespace, skip ".."
        if not before.endswith("..."):
            return False
    if _NUMBERED_LIST_DOT.search(before):
        return False
    if _INITIALISM_BEFORE_DOT.search(before):
        return False
    m = _ABBREV_BEFORE_DOT.search(before)
    if m and m.group(1).lower() in _ABBREVS:
        return False
    return True


class IncrementalSpeechChunker:
    """Emit speakable prose chunks incrementally as Markdown tokens stream in.

    Buffers fenced code blocks, tables, SPICE directives, and unclosed inline
    Markdown so TTS starts right after the first natural sentence, clause, or
    short word-group without speaking formatting syntax or pausing mid-phrase.
    """

    def __init__(
        self,
        *,
        first_sentence_min_words: int = 3,
        next_sentence_min_words: int = 2,
        first_clause_min_words: int = 4,
        next_clause_min_words: int = 8,
        first_fallback_words: int = 10,
        first_fallback_cap: int = 14,
        next_fallback_words: int = 16,
        next_fallback_cap: int = 20,
    ) -> None:
        self._first_sentence_min_words = first_sentence_min_words
        self._next_sentence_min_words = next_sentence_min_words
        self._first_clause_min_words = first_clause_min_words
        self._next_clause_min_words = next_clause_min_words
        self._first_fallback_words = first_fallback_words
        self._first_fallback_cap = first_fallback_cap
        self._next_fallback_words = next_fallback_words
        self._next_fallback_cap = next_fallback_cap

        self._buf = ""
        self._pending_line = ""
        self._in_fence: str | None = None
        self._chunks_emitted = 0

    def feed(self, delta: str) -> list[str]:
        """Consume a streaming Markdown delta and return ready-to-speak chunks."""
        if not delta:
            return []
        normalized = delta.replace("\r\n", "\n").replace("\r", "\n")
        for ch in normalized:
            if ch == "\n":
                self._commit_pending_line()
            else:
                self._pending_line += ch
        return self._drain_ready_chunks()

    def finish(self) -> list[str]:
        """Flush any remaining buffered non-fence text at stream end."""
        out = self._drain_ready_chunks()
        if self._in_fence is None:
            remaining = self._buf + self._pending_line
            if remaining.strip():
                spoken = filter_for_speech(remaining)
                if spoken and re.search(r"\w", spoken):
                    self._chunks_emitted += 1
                    out.append(spoken)
        self._buf = ""
        self._pending_line = ""
        self._in_fence = None
        return out

    def _commit_pending_line(self) -> None:
        line = self._pending_line
        self._pending_line = ""
        if self._in_fence is not None:
            stripped = line.strip()
            if stripped.startswith(self._in_fence[0] * len(self._in_fence)) and set(stripped) == {self._in_fence[0]}:
                self._in_fence = None
            return

        opened = _FENCE_OPEN.match(line)
        if opened:
            marker = opened.group(1)
            rest = line.strip()[len(marker) :]
            if rest.endswith(marker) and len(rest) >= len(marker):
                if self._buf and not self._buf.endswith("\n\n"):
                    self._buf += "\n\n"
                return
            self._in_fence = marker
            if self._buf and not self._buf.endswith("\n\n"):
                self._buf += "\n\n"
            return

        if _SPICE_DIRECTIVE.match(line) or _TABLE_LINE.match(line) or _HRULE.match(line):
            if self._buf and not self._buf.endswith("\n\n"):
                self._buf += "\n\n"
            return

        self._buf += line + "\n"

    def _active_text(self) -> str:
        if self._in_fence is not None:
            return self._buf
        if self._pending_line and (
            _PENDING_FENCE_HOLD.match(self._pending_line)
            or _PENDING_NONPROSE_HOLD.match(self._pending_line)
        ):
            return self._buf
        return self._buf + self._pending_line

    def _consume(self, count: int) -> None:
        if count <= len(self._buf):
            self._buf = self._buf[count:]
        else:
            rem = count - len(self._buf)
            self._buf = ""
            self._pending_line = self._pending_line[rem:]

    def _drain_ready_chunks(self) -> list[str]:
        chunks: list[str] = []
        while True:
            text = self._active_text()
            if not text.strip():
                break
            emitted = self._try_emit_one(text)
            if not emitted:
                break
            split_pos, spoken = emitted
            self._consume(split_pos)
            if spoken:
                self._chunks_emitted += 1
                chunks.append(spoken)
        return chunks

    def _try_emit_one(self, text: str) -> tuple[int, str] | None:
        # 1. Paragraph break (\n\n) or block line break (heading/list followed by \n)
        para_idx = text.find("\n\n")
        if para_idx != -1:
            prefix = text[:para_idx]
            split_pos = para_idx + 2
            while split_pos < len(text) and text[split_pos] == "\n":
                split_pos += 1
            if _is_safe_split_prefix(prefix):
                spoken = filter_for_speech(prefix)
                return split_pos, spoken if (spoken and re.search(r"\w", spoken)) else ""

        # 2. Sentence boundary
        sent_min = self._first_sentence_min_words if self._chunks_emitted == 0 else self._next_sentence_min_words
        for m in _SENTENCE_BOUNDARY.finditer(text):
            if not _is_real_sentence_end(text, m.start(1), m.group(1)):
                continue
            split_pos = m.end(2)
            prefix = text[:split_pos]
            if not _is_safe_split_prefix(prefix):
                continue
            spoken = filter_for_speech(prefix)
            if len(spoken.split()) >= sent_min and re.search(r"\w", spoken):
                return split_pos, spoken

        # 3. Clause boundary
        clause_min = self._first_clause_min_words if self._chunks_emitted == 0 else self._next_clause_min_words
        for m in _CLAUSE_BOUNDARY.finditer(text):
            split_pos = m.end(1)
            prefix = text[:split_pos]
            if not _is_safe_split_prefix(prefix):
                continue
            spoken = filter_for_speech(prefix)
            if len(spoken.split()) >= clause_min and re.search(r"\w", spoken):
                return split_pos, spoken

        # 4. Unpunctuated word-count fallback
        target = self._first_fallback_words if self._chunks_emitted == 0 else self._next_fallback_words
        cap = self._first_fallback_cap if self._chunks_emitted == 0 else self._next_fallback_cap
        for m in _WORD_SPACE_BOUNDARY.finditer(text):
            split_pos = m.end()
            prefix = text[:split_pos]
            if not _is_safe_split_prefix(prefix):
                continue
            spoken = filter_for_speech(prefix)
            words = spoken.split()
            wc = len(words)
            if wc < target:
                continue
            last_w = words[-1].rstrip(",.;:!?\"')").lower()
            if last_w not in _DANGLING_STOPWORDS or wc >= cap:
                if re.search(r"\w", spoken):
                    return split_pos, spoken

        return None
