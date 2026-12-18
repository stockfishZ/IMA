"""SQLite persistence for the 3-layer memory engine (PSD 4): sessions, messages, visual notes, pins, FTS5, audit."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ima.models import AuditRecord, PinRecord, VisualNote

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content         TEXT NOT NULL,
    spoken_summary  TEXT,
    has_image       INTEGER NOT NULL DEFAULT 0,
    screenshot_path TEXT,
    app_name        TEXT,
    window_title    TEXT,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS visual_notes (
    id              TEXT PRIMARY KEY,
    message_id      TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    app_name        TEXT NOT NULL,
    window_title    TEXT NOT NULL,
    entities_json   TEXT NOT NULL,
    summary         TEXT NOT NULL,
    screenshot_path TEXT NOT NULL,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pins (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    visual_note_id  TEXT NOT NULL REFERENCES visual_notes(id) ON DELETE CASCADE,
    label           TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    tier            INTEGER NOT NULL CHECK (tier BETWEEN 0 AND 3),
    action_type     TEXT NOT NULL,
    target_app      TEXT,
    target_hwnd     INTEGER,
    payload_preview TEXT NOT NULL,
    decision        TEXT NOT NULL CHECK (decision IN ('auto_read', 'approved', 'cancelled', 'blocked_policy', 'blocked_privacy', 'killed_f12')),
    result_status   TEXT,
    created_at      INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    session_id UNINDEXED,
    content,
    tokenize = 'unicode61'
);

CREATE INDEX IF NOT EXISTS idx_messages_session_created ON messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_visual_notes_message ON visual_notes(message_id);
CREATE INDEX IF NOT EXISTS idx_pins_note_active ON pins(visual_note_id, active);
CREATE INDEX IF NOT EXISTS idx_audit_log_session ON audit_log(session_id);
"""

_FTS_TOKEN = re.compile(r"\w+", re.UNICODE)


def _now() -> int:
    """Epoch seconds. Same-second rows are ordered by rowid."""
    return int(time.time())


def _new_id() -> str:
    return uuid.uuid4().hex


class MemoryStore:
    """Thread-safe SQLite store (WAL, foreign keys, FTS5). All timestamps are epoch seconds."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        # check_same_thread=False: the F12 kill-switch thread writes audit rows; access is serialised by _lock.
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def _safe_rollback(self) -> None:
        try:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------ sessions ---

    def create_session(self, title: str = "New session", session_id: str | None = None) -> str:
        sid = session_id or _new_id()
        now = _now()
        with self._lock:
            self.conn.execute(
                "INSERT INTO sessions(id, title, created_at, updated_at) VALUES (?,?,?,?)", (sid, title, now, now)
            )
        return sid

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.execute("DELETE FROM messages_fts WHERE session_id = ?", (session_id,))
                self.conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    # ------------------------------------------------------------ messages ---

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        spoken_summary: str | None = None,
        has_image: bool = False,
        screenshot_path: str | None = None,
        app_name: str | None = None,
        window_title: str | None = None,
        created_at: int | None = None,
        message_id: str | None = None,
    ) -> str:
        mid = message_id or _new_id()
        now = created_at if created_at is not None else _now()
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.execute(
                    "INSERT INTO messages(id, session_id, role, content, spoken_summary, has_image, screenshot_path,"
                    " app_name, window_title, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (mid, session_id, role, content, spoken_summary, 1 if has_image else 0, screenshot_path,
                     app_name, window_title, now),
                )
                self.conn.execute(
                    "INSERT INTO messages_fts(message_id, session_id, content) VALUES (?,?,?)", (mid, session_id, content)
                )
                self.conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise
        return mid

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return dict(row) if row else None

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, rowid", (session_id,)).fetchall()
            return [dict(r) for r in rows]

    def get_recent_messages(self, session_id: str, limit: int) -> list[dict[str, Any]]:
        """Last ``limit`` messages in chronological order."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_image_messages(self, session_id: str) -> list[dict[str, Any]]:
        """All messages carrying a screenshot, oldest first."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE session_id = ? AND has_image = 1 AND screenshot_path IS NOT NULL"
                " ORDER BY created_at, rowid",
                (session_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def search_messages(self, query: str, limit: int = 10, session_id: str | None = None) -> list[dict[str, Any]]:
        """FTS5 search. The query is tokenised and quoted so user text can never inject FTS syntax."""
        tokens = _FTS_TOKEN.findall(query or "")
        if not tokens:
            return []
        match = " ".join('"' + t.replace('"', '""') + '"' for t in tokens)
        sql = (
            "SELECT m.id AS message_id, m.session_id, m.role, m.content, m.created_at, m.app_name, m.window_title "
            "FROM messages_fts f JOIN messages m ON m.id = f.message_id WHERE messages_fts MATCH ?"
        )
        params: list[Any] = [match]
        if session_id is not None:
            sql += " AND f.session_id = ?"
            params.append(session_id)
        sql += " ORDER BY bm25(messages_fts) LIMIT ?"
        params.append(limit)
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # -------------------------------------------------------- visual notes ---

    def add_visual_note(self, note: VisualNote) -> VisualNote:
        with self._lock:
            self.conn.execute(
                "INSERT INTO visual_notes(id, message_id, session_id, app_name, window_title, entities_json, summary,"
                " screenshot_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (note.id, note.message_id, note.session_id, note.app_name, note.window_title,
                 json.dumps(note.entities, ensure_ascii=False), note.summary, note.screenshot_path, note.created_at),
            )
        return note

    def upsert_visual_note(self, note: VisualNote) -> VisualNote:
        """Update the latest visual note for ``note.message_id`` or insert a new one."""
        with self._lock:
            existing = self.conn.execute(
                "SELECT id FROM visual_notes WHERE message_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (note.message_id,),
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE visual_notes SET app_name = ?, window_title = ?, entities_json = ?, summary = ?,"
                    " screenshot_path = ? WHERE id = ?",
                    (
                        note.app_name,
                        note.window_title,
                        json.dumps(note.entities, ensure_ascii=False),
                        note.summary,
                        note.screenshot_path,
                        existing["id"],
                    ),
                )
                return note.model_copy(update={"id": existing["id"]})
            return self.add_visual_note(note)

    @staticmethod
    def _note_from_row(row: sqlite3.Row) -> VisualNote:
        return VisualNote(
            id=row["id"], message_id=row["message_id"], session_id=row["session_id"], app_name=row["app_name"],
            window_title=row["window_title"], entities=json.loads(row["entities_json"] or "{}"),
            summary=row["summary"], screenshot_path=row["screenshot_path"], created_at=row["created_at"],
        )

    def get_visual_note(self, note_id: str) -> VisualNote | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM visual_notes WHERE id = ?", (note_id,)).fetchone()
            return self._note_from_row(row) if row else None

    def get_visual_note_for_message(self, message_id: str) -> VisualNote | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM visual_notes WHERE message_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (message_id,)
            ).fetchone()
            return self._note_from_row(row) if row else None

    # ---------------------------------------------------------------- pins ---

    def toggle_pin(self, session_id: str, visual_note_id: str, label: str | None = None) -> bool:
        """Pin a visual note, or unpin it if already pinned. Returns the new ``active`` state."""
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                active = self.conn.execute(
                    "SELECT id FROM pins WHERE visual_note_id = ? AND active = 1", (visual_note_id,)
                ).fetchall()
                if active:
                    self.conn.execute("UPDATE pins SET active = 0 WHERE visual_note_id = ?", (visual_note_id,))
                    self.conn.execute("COMMIT")
                    return False
                if not label:
                    note = self.get_visual_note(visual_note_id)
                    label = f"{note.app_name} · {note.window_title}" if note else "Pinned screen"
                existing = self.conn.execute(
                    "SELECT id FROM pins WHERE visual_note_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (visual_note_id,),
                ).fetchone()
                if existing:
                    self.conn.execute(
                        "UPDATE pins SET active = 1, session_id = ?, label = ?, created_at = ? WHERE id = ?",
                        (session_id, label, _now(), existing["id"]),
                    )
                else:
                    self.conn.execute(
                        "INSERT INTO pins(id, session_id, visual_note_id, label, active, created_at) VALUES (?,?,?,?,1,?)",
                        (_new_id(), session_id, visual_note_id, label, _now()),
                    )
                self.conn.execute("COMMIT")
                return True
            except Exception:
                self._safe_rollback()
                raise

    def list_active_pins(self, session_id: str | None = None) -> list[PinRecord]:
        """Active pins, newest first. ``session_id=None`` returns pins from every session (Layer 3 is global)."""
        sql = "SELECT * FROM pins WHERE active = 1"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            sql += " AND session_id = ?"
            params = (session_id,)
        sql += " ORDER BY created_at DESC, rowid DESC"
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [
                PinRecord(id=r["id"], session_id=r["session_id"], visual_note_id=r["visual_note_id"], label=r["label"],
                          active=bool(r["active"]), created_at=r["created_at"])
                for r in rows
            ]

    # --------------------------------------------------------------- audit ---

    def log_audit(self, entry: AuditRecord) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit_log(id, session_id, tier, action_type, target_app, target_hwnd, payload_preview,"
                " decision, result_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (entry.id, entry.session_id, int(entry.tier), entry.action_type, entry.target_app, entry.target_hwnd,
                 entry.payload_preview, entry.decision, entry.result_status, entry.created_at),
            )
