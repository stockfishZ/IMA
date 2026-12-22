//! Thread-safe SQLite + FTS5 persistence for IMA's 3-layer memory engine.
//! Exact schema and query semantics matching `ima/memory/store.py`.

use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use indexmap::IndexMap;
use regex::Regex;
use rusqlite::{params, params_from_iter, types::Value, Connection, OptionalExtension, Row};
use uuid::Uuid;

pub const SCHEMA_SQL: &str = r#"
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
"#;

fn fts_token_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\w+").expect("valid fts token regex"))
}

fn now_epoch() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn new_id() -> String {
    Uuid::new_v4().simple().to_string()
}

pub fn build_fts_query(query: &str) -> Option<String> {
    let tokens: Vec<String> = fts_token_re()
        .find_iter(query)
        .map(|m| format!("\"{}\"", m.as_str().replace('"', "\"\"")))
        .collect();
    if tokens.is_empty() {
        None
    } else {
        Some(tokens.join(" "))
    }
}

#[derive(Debug, Clone)]
pub struct SessionRow {
    pub id: String,
    pub title: String,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone)]
pub struct MessageRow {
    pub id: String,
    pub session_id: String,
    pub role: String,
    pub content: String,
    pub spoken_summary: Option<String>,
    pub has_image: i64,
    pub screenshot_path: Option<String>,
    pub app_name: Option<String>,
    pub window_title: Option<String>,
    pub created_at: i64,
}

#[derive(Debug, Clone)]
pub struct SearchHit {
    pub message_id: String,
    pub session_id: String,
    pub role: String,
    pub content: String,
    pub created_at: i64,
    pub app_name: Option<String>,
    pub window_title: Option<String>,
}

#[derive(Debug, Clone)]
pub struct NoteRow {
    pub id: String,
    pub message_id: String,
    pub session_id: String,
    pub app_name: String,
    pub window_title: String,
    pub entities_json: String,
    pub summary: String,
    pub screenshot_path: String,
    pub created_at: i64,
}

#[derive(Debug, Clone)]
pub struct PinRow {
    pub id: String,
    pub session_id: String,
    pub visual_note_id: String,
    pub label: String,
    pub active: bool,
    pub created_at: i64,
}

#[derive(Debug, Clone)]
pub struct AuditRow {
    pub id: String,
    pub session_id: String,
    pub tier: i64,
    pub action_type: String,
    pub target_app: Option<String>,
    pub target_hwnd: Option<i64>,
    pub payload_preview: String,
    pub decision: String,
    pub result_status: Option<String>,
    pub created_at: i64,
}

fn msg_from_row(row: &Row<'_>) -> rusqlite::Result<MessageRow> {
    Ok(MessageRow {
        id: row.get("id")?,
        session_id: row.get("session_id")?,
        role: row.get("role")?,
        content: row.get("content")?,
        spoken_summary: row.get("spoken_summary")?,
        has_image: row.get("has_image")?,
        screenshot_path: row.get("screenshot_path")?,
        app_name: row.get("app_name")?,
        window_title: row.get("window_title")?,
        created_at: row.get("created_at")?,
    })
}

fn note_from_row(row: &Row<'_>) -> rusqlite::Result<NoteRow> {
    Ok(NoteRow {
        id: row.get("id")?,
        message_id: row.get("message_id")?,
        session_id: row.get("session_id")?,
        app_name: row.get("app_name")?,
        window_title: row.get("window_title")?,
        entities_json: row.get("entities_json")?,
        summary: row.get("summary")?,
        screenshot_path: row.get("screenshot_path")?,
        created_at: row.get("created_at")?,
    })
}

pub struct MemoryStore {
    conn: Mutex<Option<Connection>>,
}

impl MemoryStore {
    pub fn open(db_path: impl AsRef<Path>) -> rusqlite::Result<Self> {
        let path = db_path.as_ref();
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = std::fs::create_dir_all(parent);
            }
        }
        let conn = Connection::open(path)?;
        conn.execute_batch(
            "PRAGMA journal_mode = WAL;
             PRAGMA synchronous = NORMAL;
             PRAGMA busy_timeout = 5000;
             PRAGMA foreign_keys = ON;",
        )?;
        conn.execute_batch(SCHEMA_SQL)?;
        Ok(Self {
            conn: Mutex::new(Some(conn)),
        })
    }

    pub fn close(&self) {
        let mut guard = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        guard.take();
    }

    fn with_conn<T, F>(&self, f: F) -> rusqlite::Result<T>
    where
        F: FnOnce(&Connection) -> rusqlite::Result<T>,
    {
        let guard = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let conn = guard.as_ref().ok_or(rusqlite::Error::InvalidQuery)?;
        f(conn)
    }

    pub fn create_session(&self, title: &str, session_id: Option<&str>) -> rusqlite::Result<String> {
        let sid = session_id
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(new_id);
        let now = now_epoch();
        self.with_conn(|conn| {
            conn.execute(
                "INSERT INTO sessions(id, title, created_at, updated_at) VALUES (?,?,?,?)",
                params![sid, title, now, now],
            )?;
            Ok(sid)
        })
    }

    pub fn list_sessions(&self, limit: i64) -> rusqlite::Result<Vec<SessionRow>> {
        self.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, title, created_at, updated_at FROM sessions ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            )?;
            let rows = stmt
                .query_map(params![limit], |r| {
                    Ok(SessionRow {
                        id: r.get(0)?,
                        title: r.get(1)?,
                        created_at: r.get(2)?,
                        updated_at: r.get(3)?,
                    })
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(rows)
        })
    }

    pub fn delete_session(&self, session_id: &str) -> rusqlite::Result<()> {
        self.with_conn(|conn| {
            let tx = conn.unchecked_transaction()?;
            tx.execute(
                "DELETE FROM messages_fts WHERE session_id = ?",
                params![session_id],
            )?;
            tx.execute("DELETE FROM sessions WHERE id = ?", params![session_id])?;
            tx.commit()
        })
    }

    #[allow(clippy::too_many_arguments)]
    pub fn add_message(
        &self,
        session_id: &str,
        role: &str,
        content: &str,
        spoken_summary: Option<&str>,
        has_image: bool,
        screenshot_path: Option<&str>,
        app_name: Option<&str>,
        window_title: Option<&str>,
        created_at: Option<i64>,
        message_id: Option<&str>,
    ) -> rusqlite::Result<String> {
        let mid = message_id
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(new_id);
        let now = created_at.unwrap_or_else(now_epoch);
        self.with_conn(|conn| {
            let tx = conn.unchecked_transaction()?;
            tx.execute(
                "INSERT INTO messages(id, session_id, role, content, spoken_summary, has_image, screenshot_path, app_name, window_title, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                params![
                    mid,
                    session_id,
                    role,
                    content,
                    spoken_summary,
                    if has_image { 1 } else { 0 },
                    screenshot_path,
                    app_name,
                    window_title,
                    now
                ],
            )?;
            tx.execute(
                "INSERT INTO messages_fts(message_id, session_id, content) VALUES (?,?,?)",
                params![mid, session_id, content],
            )?;
            tx.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                params![now, session_id],
            )?;
            tx.commit()?;
            Ok(mid)
        })
    }

    pub fn get_message(&self, message_id: &str) -> rusqlite::Result<Option<MessageRow>> {
        self.with_conn(|conn| {
            conn.query_row(
                "SELECT * FROM messages WHERE id = ?",
                params![message_id],
                msg_from_row,
            )
            .optional()
        })
    }

    pub fn get_messages(&self, session_id: &str) -> rusqlite::Result<Vec<MessageRow>> {
        self.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, rowid",
            )?;
            let rows = stmt
                .query_map(params![session_id], msg_from_row)?
                .collect::<rusqlite::Result<Vec<_>>>();
            rows
        })
    }

    pub fn get_recent_messages(
        &self,
        session_id: &str,
        limit: i64,
    ) -> rusqlite::Result<Vec<MessageRow>> {
        self.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            )?;
            let mut rows = stmt
                .query_map(params![session_id, limit], msg_from_row)?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            rows.reverse();
            Ok(rows)
        })
    }

    pub fn get_image_messages(&self, session_id: &str) -> rusqlite::Result<Vec<MessageRow>> {
        self.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT * FROM messages WHERE session_id = ? AND has_image = 1 AND screenshot_path IS NOT NULL ORDER BY created_at, rowid",
            )?;
            let rows = stmt
                .query_map(params![session_id], msg_from_row)?
                .collect::<rusqlite::Result<Vec<_>>>();
            rows
        })
    }

    pub fn search_messages(
        &self,
        query: &str,
        limit: i64,
        session_id: Option<&str>,
    ) -> rusqlite::Result<Vec<SearchHit>> {
        let Some(match_expr) = build_fts_query(query) else {
            return Ok(Vec::new());
        };
        let mut sql = String::from(
            "SELECT m.id AS message_id, m.session_id, m.role, m.content, m.created_at, m.app_name, m.window_title \
             FROM messages_fts f JOIN messages m ON m.id = f.message_id WHERE messages_fts MATCH ?",
        );
        let mut bind: Vec<Value> = vec![Value::Text(match_expr)];
        if let Some(sid) = session_id {
            sql.push_str(" AND f.session_id = ?");
            bind.push(Value::Text(sid.to_string()));
        }
        sql.push_str(" ORDER BY bm25(messages_fts) LIMIT ?");
        bind.push(Value::Integer(limit));

        self.with_conn(|conn| {
            let mut stmt = conn.prepare(&sql)?;
            let rows = stmt
                .query_map(params_from_iter(bind), |r| {
                    Ok(SearchHit {
                        message_id: r.get(0)?,
                        session_id: r.get(1)?,
                        role: r.get(2)?,
                        content: r.get(3)?,
                        created_at: r.get(4)?,
                        app_name: r.get(5)?,
                        window_title: r.get(6)?,
                    })
                })?
                .collect::<rusqlite::Result<Vec<_>>>();
            rows
        })
    }

    pub fn add_visual_note(&self, note: &NoteRow) -> rusqlite::Result<()> {
        self.with_conn(|conn| {
            conn.execute(
                "INSERT INTO visual_notes(id, message_id, session_id, app_name, window_title, entities_json, summary, screenshot_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                params![
                    note.id,
                    note.message_id,
                    note.session_id,
                    note.app_name,
                    note.window_title,
                    note.entities_json,
                    note.summary,
                    note.screenshot_path,
                    note.created_at
                ],
            )?;
            Ok(())
        })
    }

    pub fn upsert_visual_note(&self, note: &NoteRow) -> rusqlite::Result<String> {
        self.with_conn(|conn| {
            let existing: Option<String> = conn
                .query_row(
                    "SELECT id FROM visual_notes WHERE message_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    params![note.message_id],
                    |r| r.get(0),
                )
                .optional()?;
            if let Some(eid) = existing {
                conn.execute(
                    "UPDATE visual_notes SET app_name = ?, window_title = ?, entities_json = ?, summary = ?, screenshot_path = ? WHERE id = ?",
                    params![
                        note.app_name,
                        note.window_title,
                        note.entities_json,
                        note.summary,
                        note.screenshot_path,
                        eid
                    ],
                )?;
                Ok(eid)
            } else {
                conn.execute(
                    "INSERT INTO visual_notes(id, message_id, session_id, app_name, window_title, entities_json, summary, screenshot_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    params![
                        note.id,
                        note.message_id,
                        note.session_id,
                        note.app_name,
                        note.window_title,
                        note.entities_json,
                        note.summary,
                        note.screenshot_path,
                        note.created_at
                    ],
                )?;
                Ok(note.id.clone())
            }
        })
    }

    pub fn get_visual_note(&self, note_id: &str) -> rusqlite::Result<Option<NoteRow>> {
        self.with_conn(|conn| {
            conn.query_row(
                "SELECT * FROM visual_notes WHERE id = ?",
                params![note_id],
                note_from_row,
            )
            .optional()
        })
    }

    pub fn get_visual_note_for_message(
        &self,
        message_id: &str,
    ) -> rusqlite::Result<Option<NoteRow>> {
        self.with_conn(|conn| {
            conn.query_row(
                "SELECT * FROM visual_notes WHERE message_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                params![message_id],
                note_from_row,
            )
            .optional()
        })
    }

    pub fn toggle_pin(
        &self,
        session_id: &str,
        visual_note_id: &str,
        label: Option<&str>,
    ) -> rusqlite::Result<bool> {
        self.with_conn(|conn| {
            let tx = conn.unchecked_transaction()?;
            let active_count: i64 = tx.query_row(
                "SELECT COUNT(*) FROM pins WHERE visual_note_id = ? AND active = 1",
                params![visual_note_id],
                |r| r.get(0),
            )?;
            if active_count > 0 {
                tx.execute(
                    "UPDATE pins SET active = 0 WHERE visual_note_id = ?",
                    params![visual_note_id],
                )?;
                tx.commit()?;
                return Ok(false);
            }
            let final_label = match label.filter(|s| !s.is_empty()) {
                Some(l) => l.to_string(),
                None => {
                    let info: Option<(String, String)> = tx
                        .query_row(
                            "SELECT app_name, window_title FROM visual_notes WHERE id = ?",
                            params![visual_note_id],
                            |r| Ok((r.get(0)?, r.get(1)?)),
                        )
                        .optional()?;
                    match info {
                        Some((app, title)) => format!("{app} · {title}"),
                        None => "Pinned screen".to_string(),
                    }
                }
            };
            let existing: Option<String> = tx
                .query_row(
                    "SELECT id FROM pins WHERE visual_note_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    params![visual_note_id],
                    |r| r.get(0),
                )
                .optional()?;
            let now = now_epoch();
            if let Some(eid) = existing {
                tx.execute(
                    "UPDATE pins SET active = 1, session_id = ?, label = ?, created_at = ? WHERE id = ?",
                    params![session_id, final_label, now, eid],
                )?;
            } else {
                tx.execute(
                    "INSERT INTO pins(id, session_id, visual_note_id, label, active, created_at) VALUES (?,?,?,?,1,?)",
                    params![new_id(), session_id, visual_note_id, final_label, now],
                )?;
            }
            tx.commit()?;
            Ok(true)
        })
    }

    pub fn list_active_pins(&self, session_id: Option<&str>) -> rusqlite::Result<Vec<PinRow>> {
        self.with_conn(|conn| {
            let (sql, bind): (&str, Vec<Value>) = match session_id {
                Some(sid) => (
                    "SELECT id, session_id, visual_note_id, label, active, created_at FROM pins WHERE active = 1 AND session_id = ? ORDER BY created_at DESC, rowid DESC",
                    vec![Value::Text(sid.to_string())],
                ),
                None => (
                    "SELECT id, session_id, visual_note_id, label, active, created_at FROM pins WHERE active = 1 ORDER BY created_at DESC, rowid DESC",
                    vec![],
                ),
            };
            let mut stmt = conn.prepare(sql)?;
            let rows = stmt
                .query_map(params_from_iter(bind), |r| {
                    let active_int: i64 = r.get(4)?;
                    Ok(PinRow {
                        id: r.get(0)?,
                        session_id: r.get(1)?,
                        visual_note_id: r.get(2)?,
                        label: r.get(3)?,
                        active: active_int != 0,
                        created_at: r.get(5)?,
                    })
                })?
                .collect::<rusqlite::Result<Vec<_>>>();
            rows
        })
    }

    pub fn log_audit(&self, entry: &AuditRow) -> rusqlite::Result<()> {
        self.with_conn(|conn| {
            conn.execute(
                "INSERT INTO audit_log(id, session_id, tier, action_type, target_app, target_hwnd, payload_preview, decision, result_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                params![
                    entry.id,
                    entry.session_id,
                    entry.tier,
                    entry.action_type,
                    entry.target_app,
                    entry.target_hwnd,
                    entry.payload_preview,
                    entry.decision,
                    entry.result_status,
                    entry.created_at
                ],
            )?;
            Ok(())
        })
    }
}

pub fn serialize_entities(entities: &IndexMap<String, String>) -> String {
    serde_json::to_string(entities).unwrap_or_else(|_| "{}".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fts_query_quotes_injection_tokens() {
        assert_eq!(
            build_fts_query("R2 OR \"DROP TABLE\""),
            Some("\"R2\" \"OR\" \"DROP\" \"TABLE\"".to_string())
        );
        assert_eq!(build_fts_query("!!!"), None);
    }

    #[test]
    fn session_message_fts_pin_and_audit_roundtrip() {
        let dir = std::env::temp_dir().join(format!("ima_core_test_{}", new_id()));
        let db = dir.join("memory.db");
        let store = MemoryStore::open(&db).expect("open db");
        let sid = store.create_session("Test", None).expect("session");
        let mid = store
            .add_message(&sid, "user", "Check buck converter R2=10k", None, true, Some("a.webp"), Some("ltspice"), Some("Buck"), Some(100), None)
            .expect("msg");
        let hits = store.search_messages("buck", 5, Some(&sid)).expect("search");
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].message_id, mid);

        let note = NoteRow {
            id: new_id(),
            message_id: mid,
            session_id: sid.clone(),
            app_name: "ltspice".into(),
            window_title: "Buck".into(),
            entities_json: "{\"R2\":\"10k\"}".into(),
            summary: "Buck schematic".into(),
            screenshot_path: "a.webp".into(),
            created_at: 100,
        };
        store.add_visual_note(&note).expect("note");
        assert!(store.toggle_pin(&sid, &note.id, None).expect("pin on"));
        assert_eq!(store.list_active_pins(None).expect("pins").len(), 1);
        assert!(!store.toggle_pin(&sid, &note.id, None).expect("pin off"));

        store
            .log_audit(&AuditRow {
                id: new_id(),
                session_id: sid.clone(),
                tier: 0,
                action_type: "read_file".into(),
                target_app: Some("code".into()),
                target_hwnd: Some(123),
                payload_preview: "foo.py".into(),
                decision: "auto_read".into(),
                result_status: Some("ok".into()),
                created_at: 101,
            })
            .expect("audit");
        store.close();
        let _ = std::fs::remove_dir_all(&dir);
    }
}
