//! Layer 2: compress expired raw screenshots into ~60-token structured Visual Notes.
//! Exact behavioral port of `ima/memory/visual_notes.py`.

use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

use indexmap::IndexMap;
use regex::Regex;
use uuid::Uuid;

pub const SUMMARY_TOKEN_BUDGET: usize = 60;
pub const MAX_ENTITIES: usize = 12;

fn refdes_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"\b((?:[RCLDQU]\d{1,3})|(?:C(?:in|out)|L(?:in|out)|V(?:in|out|ref)|R(?:load|fb)))\s*[=:]?\s*(\d+(?:\.\d+)?\s?(?:[pnuµmkKMG]|meg)?(?:[FHΩVA]|ohm)?(?:/\d+(?:\.\d+)?V)?)",
        )
        .expect("valid refdes regex")
    })
}

fn ic_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\b(\d[NJ]\d{3,4}[A-Z]?|[A-Z]{2,5}\d{2,5}[A-Z]{0,3})\b").expect("valid ic regex")
    })
}

fn fence_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?s)```.*?```").expect("valid fence regex"))
}

fn unit_char_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[A-Za-zΩµ]").expect("valid unit regex"))
}

fn pure_refdes_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[RCLDQU]\d{1,3}$").expect("valid pure refdes regex"))
}

fn markup_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[#*_>`|]+").expect("valid markup regex"))
}

fn ws_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").expect("valid ws regex"))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisualNoteRecord {
    pub id: String,
    pub message_id: String,
    pub session_id: String,
    pub app_name: String,
    pub window_title: String,
    pub entities: IndexMap<String, String>,
    pub summary: String,
    pub screenshot_path: String,
    pub created_at: i64,
}

pub fn estimate_tokens(text: &str) -> usize {
    if text.is_empty() {
        0
    } else {
        let chars = text.chars().count();
        chars.div_ceil(4)
    }
}

pub fn extract_entities(text: &str) -> IndexMap<String, String> {
    let mut entities: IndexMap<String, String> = IndexMap::new();
    for caps in refdes_re().captures_iter(text) {
        let key = caps[1].to_string();
        let value = caps[2].trim().to_string();
        if !unit_char_re().is_match(&value) || entities.contains_key(&key) {
            continue;
        }
        entities.insert(key, value);
    }
    let mut parts = 0usize;
    for caps in ic_re().captures_iter(text) {
        let m = &caps[1];
        if entities.values().any(|v| v == m) || pure_refdes_re().is_match(m) {
            continue;
        }
        parts += 1;
        let k = if parts == 1 {
            "ic".to_string()
        } else {
            format!("part{parts}")
        };
        entities.insert(k, m.to_string());
    }
    entities.truncate(MAX_ENTITIES);
    entities
}

pub fn summarize(text: &str) -> String {
    let body = fence_re().replace_all(text, " ");
    let body = markup_re().replace_all(&body, " ");
    let body = ws_re().replace_all(&body, " ");
    let body = body.trim();
    let limit = SUMMARY_TOKEN_BUDGET * 4;
    if body.chars().count() <= limit {
        return body.to_string();
    }
    let cut: String = body.chars().take(limit - 1).collect();
    let trimmed = if let Some(pos) = cut.rfind(' ') {
        &cut[..pos]
    } else {
        cut.as_str()
    };
    format!("{}…", trimmed.trim_end_matches([' ', ',', ';', ':', '.']))
}

#[allow(clippy::too_many_arguments)]
pub fn build_note_record(
    message_id: &str,
    session_id: &str,
    app_name: &str,
    window_title: &str,
    screenshot_path: &str,
    text: &str,
    summary: Option<&str>,
    entities: Option<IndexMap<String, String>>,
    created_at: Option<i64>,
    note_id: Option<&str>,
) -> VisualNoteRecord {
    let source = match summary {
        Some(s) if !s.is_empty() => s,
        _ => text,
    };
    let mut final_summary = summarize(source);
    if estimate_tokens(&final_summary) > SUMMARY_TOKEN_BUDGET {
        final_summary = summarize(&final_summary);
    }
    let final_entities = match entities {
        Some(e) if !e.is_empty() => e,
        _ => extract_entities(text),
    };
    let id = match note_id {
        Some(n) if !n.is_empty() => n.to_string(),
        _ => Uuid::new_v4().simple().to_string(),
    };
    let ts = created_at.unwrap_or_else(|| {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0)
    });
    VisualNoteRecord {
        id,
        message_id: message_id.to_string(),
        session_id: session_id.to_string(),
        app_name: if app_name.is_empty() {
            "unknown".to_string()
        } else {
            app_name.to_string()
        },
        window_title: window_title.to_string(),
        entities: final_entities,
        summary: if final_summary.is_empty() {
            "(no description)".to_string()
        } else {
            final_summary
        },
        screenshot_path: screenshot_path.to_string(),
        created_at: ts,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_components_and_ics() {
        let e = extract_entities("Checked R2=10k and Cout: 47µF with LM2596 and NE555");
        assert_eq!(e.get("R2").map(String::as_str), Some("10k"));
        assert_eq!(e.get("Cout").map(String::as_str), Some("47µF"));
        assert_eq!(e.get("ic").map(String::as_str), Some("LM2596"));
        assert_eq!(e.get("part2").map(String::as_str), Some("NE555"));
    }

    #[test]
    fn summarizes_fences_and_truncates() {
        assert_eq!(summarize("Hello ```code block``` **world**"), "Hello world");
        let long = "word ".repeat(80);
        let s = summarize(&long);
        assert!(s.ends_with('…'));
        assert!(s.chars().count() <= SUMMARY_TOKEN_BUDGET * 4);
    }
}
