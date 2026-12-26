"""Layer 2: compress expired raw screenshots into ~60-token structured Visual Notes."""

from __future__ import annotations

import math
import re
import time
import uuid

from ima.models import VisualNote
from ima.rust_bridge import rust_module

SUMMARY_TOKEN_BUDGET = 60
MAX_ENTITIES = 12

_VALUE = r"\d+(?:\.\d+)?\s?(?:[pnuµmkKMG]|meg)?(?:[FHΩVA]|ohm)?(?:/\d+(?:\.\d+)?V)?"
_REFDES = re.compile(r"\b((?:[RCLDQU]\d{1,3})|(?:C(?:in|out)|L(?:in|out)|V(?:in|out|ref)|R(?:load|fb)))\s*[=:]?\s*(" + _VALUE + ")")
_IC = re.compile(r"\b(\d[NJ]\d{3,4}[A-Z]?|[A-Z]{2,5}\d{2,5}[A-Z]{0,3})\b")
_FENCE = re.compile(r"```.*?```", re.DOTALL)
_URL_RE = re.compile(r"\bhttps?://[^\s<>\"')\]\}]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\s<>\"'|?*\\]+\\)*[^\s<>\"'|?*\\,;)]+")
_REL_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_/:\\])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:py|rs|ts|tsx|js|jsx|json|toml|md|txt|yaml|yml|csv|asc|kicad_sch|docx|xlsx|pdf|ps1|bat)\b"
)
_ERROR_RE = re.compile(
    r"\b(?:HTTP\s+[45]\d{2}|0x[0-9A-Fa-f]{6,8}|ERR_[A-Z0-9_]{2,24}|E(?:NOENT|ACCES|CONNREFUSED|TIMEDOUT|PERM)|"
    r"[A-Z][a-zA-Z]{2,28}(?:Error|Exception)(?::\s*[^\n.;]{1,36})?)\b"
)
_APP_EXE_RE = re.compile(r"\b([A-Za-z0-9_-]{2,28}\.exe)\b", re.IGNORECASE)
_KNOWN_APPS_RE = re.compile(
    r"\b(Google Chrome|Microsoft Edge|VS Code|Visual Studio Code|PowerShell|File Explorer|"
    r"LTspice|KiCad|GeoGuessr|Figma|Excel|PowerPoint|Notepad|Discord|Spotify|Firefox)\b",
    re.IGNORECASE,
)


def _add_entity(entities: dict[str, str], prefix: str, value: str, max_len: int = 56) -> None:
    if len(entities) >= MAX_ENTITIES:
        return
    clean = " ".join(str(value or "").split()).rstrip(".,;:")
    if not clean:
        return
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    if clean in entities.values():
        return
    if prefix not in entities:
        entities[prefix] = clean
        return
    idx = 2
    while f"{prefix}{idx}" in entities:
        idx += 1
    entities[f"{prefix}{idx}"] = clean


class VisualNoteCompressor:
    """Deterministic note builder; a VLM-supplied summary/entities (``AssistantReply``) take precedence."""

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """Cheap token estimate (~4 chars/token) used for budgeting without a tokenizer dependency."""
        rs = rust_module()
        if rs is not None:
            return rs.estimate_tokens(text or "")
        return math.ceil(len(text) / 4) if text else 0

    def extract_entities(self, text: str) -> dict[str, str]:
        """Pull EE values/parts plus general Windows entities (paths, URLs, errors, apps) from text."""
        raw = text or ""
        rs = rust_module()
        if rs is not None:
            entities: dict[str, str] = dict(rs.extract_entities(raw))
        else:
            entities = {}
            for key, value in _REFDES.findall(raw):
                value = value.strip()
                if not re.search(r"[A-Za-zΩµ]", value) or key in entities:
                    continue
                entities[key] = value
            parts = 0
            for match in _IC.findall(raw):
                if match in entities.values() or re.fullmatch(r"[RCLDQU]\d{1,3}", match):
                    continue
                parts += 1
                entities["ic" if parts == 1 else f"part{parts}"] = match

        prose = _FENCE.sub(" ", raw)
        for m in _URL_RE.finditer(prose):
            _add_entity(entities, "url", m.group(0), max_len=64)
        prose_no_urls = _URL_RE.sub(" ", prose)
        for m in _WIN_PATH_RE.finditer(prose_no_urls):
            _add_entity(entities, "file", m.group(0), max_len=56)
        for m in _REL_FILE_RE.finditer(prose_no_urls):
            _add_entity(entities, "file", m.group(0), max_len=56)
        for m in _ERROR_RE.finditer(prose_no_urls):
            _add_entity(entities, "err", m.group(0), max_len=48)
        for m in _APP_EXE_RE.finditer(prose_no_urls):
            _add_entity(entities, "app", m.group(1), max_len=32)
        for m in _KNOWN_APPS_RE.finditer(prose_no_urls):
            _add_entity(entities, "app", m.group(1), max_len=32)

        return dict(list(entities.items())[:MAX_ENTITIES])

    def summarize(self, text: str, app_name: str = "", window_title: str = "") -> str:
        """Condense ``text`` to <= 60 estimated tokens, collapsing code fences and whitespace."""
        rs = rust_module()
        if rs is not None:
            return rs.summarize_note(text or "")
        body = _FENCE.sub(" ", text or "")
        body = re.sub(r"[#*_>`|]+", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
        limit = SUMMARY_TOKEN_BUDGET * 4
        if len(body) <= limit:
            return body
        cut = body[: limit - 1]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        return cut.rstrip(" ,;:.") + "…"

    def build_note_record(
        self,
        *,
        message_id: str,
        session_id: str,
        app_name: str,
        window_title: str,
        screenshot_path: str,
        text: str = "",
        summary: str | None = None,
        entities: dict[str, str] | None = None,
        created_at: int | None = None,
        note_id: str | None = None,
    ) -> VisualNote:
        final_summary = self.summarize(summary if summary else text)
        if self.estimate_tokens(final_summary) > SUMMARY_TOKEN_BUDGET:
            final_summary = self.summarize(final_summary)
        final_entities = dict(entities) if entities else self.extract_entities(text)
        return VisualNote(
            id=note_id or uuid.uuid4().hex,
            message_id=message_id,
            session_id=session_id,
            app_name=app_name or "unknown",
            window_title=window_title or "",
            entities=final_entities,
            summary=final_summary or "(no description)",
            screenshot_path=screenshot_path,
            created_at=created_at if created_at is not None else int(time.time()),
        )
