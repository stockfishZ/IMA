//! Pre-capture privacy blackout guard.
//! Exact behavioral port of `ima/vision/privacy_guard.py`.

use std::collections::HashSet;
use std::sync::Mutex;

use caseless::default_case_fold_str;
use unicode_general_category::{get_general_category, GeneralCategory};
use unicode_normalization::UnicodeNormalization;

/// Match Python's `ntpath.basename` for Windows paths after `/` -> `\\` replacement.
fn ntpath_basename(raw: &str) -> &str {
    let normalized_end = raw;
    // Strip drive prefix `C:` if present without splitting on it wrongly.
    let without_drive = {
        let bytes = normalized_end.as_bytes();
        if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
            &normalized_end[2..]
        } else {
            normalized_end
        }
    };
    match without_drive.rfind('\\') {
        Some(idx) => &without_drive[idx + 1..],
        None => without_drive,
    }
}

/// NFKC-normalise, drop `Cf` / `Cc` / `Cs` chars, full Unicode casefold, strip.
pub fn fold(text: &str) -> String {
    let filtered: String = text
        .nfkc()
        .filter(|&ch| {
            !matches!(
                get_general_category(ch),
                GeneralCategory::Format | GeneralCategory::Control | GeneralCategory::Surrogate
            )
        })
        .collect();
    default_case_fold_str(&filtered).trim().to_string()
}

/// Lower-cased executable base name without a single trailing `.exe` suffix.
pub fn exe_stem(process_name: &str) -> String {
    let folded = fold(process_name).replace('/', "\\");
    let name = ntpath_basename(&folded);
    if let Some(stem) = name.strip_suffix(".exe") {
        stem.to_string()
    } else {
        name.to_string()
    }
}

pub struct PrivacyGuard {
    processes: HashSet<String>,
    keywords: Vec<String>,
    shield: Mutex<bool>,
}

impl PrivacyGuard {
    pub fn new<I1, I2, S1, S2>(blocked_processes: I1, blocked_title_keywords: I2) -> Self
    where
        I1: IntoIterator<Item = S1>,
        I2: IntoIterator<Item = S2>,
        S1: AsRef<str>,
        S2: AsRef<str>,
    {
        let processes = blocked_processes
            .into_iter()
            .filter_map(|p| {
                let s = p.as_ref();
                if s.is_empty() {
                    None
                } else {
                    Some(exe_stem(s))
                }
            })
            .collect();
        let keywords = blocked_title_keywords
            .into_iter()
            .filter_map(|k| {
                let f = fold(k.as_ref());
                if f.is_empty() {
                    None
                } else {
                    Some(f)
                }
            })
            .collect();
        Self {
            processes,
            keywords,
            shield: Mutex::new(false),
        }
    }

    pub fn manual_shield(&self) -> bool {
        *self.shield.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn set_manual_shield(&self, enabled: bool) {
        *self.shield.lock().unwrap_or_else(|e| e.into_inner()) = enabled;
    }

    /// Return `(blocked, reason)` for `(process_name, window_title)`.
    pub fn check_window(&self, process_name: &str, window_title: &str) -> (bool, Option<String>) {
        let replaced = process_name.replace('/', "\\");
        let base = ntpath_basename(&replaced);
        let app = if base.is_empty() { "unknown app" } else { base };

        if self.manual_shield() {
            return (
                true,
                Some(format!("Privacy Shield is on - capture blocked for {app}")),
            );
        }

        let stem = exe_stem(process_name);
        if stem.is_empty() || stem == "unknown" {
            return (
                true,
                Some(format!(
                    "Privacy Shield blocked capture for {app} (unidentified process)"
                )),
            );
        }

        if self.processes.contains(&stem) {
            return (
                true,
                Some(format!("Privacy Shield blocked capture for {app}")),
            );
        }

        let title = fold(window_title);
        for keyword in &self.keywords {
            if title.contains(keyword.as_str()) {
                return (
                    true,
                    Some(format!(
                        "Privacy Shield blocked capture for {app} (sensitive window title)"
                    )),
                );
            }
        }

        (false, None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fold_strips_zero_width_and_casefolds_eszett() {
        assert_eq!(fold("Kee\u{200B}Pass"), "keepass");
        assert_eq!(fold("Straße"), "strasse");
        assert_eq!(exe_stem("C:/Program Files/1Password.EXE"), "1password");
        assert_eq!(exe_stem("C:foo.exe"), "foo");
    }

    #[test]
    fn guard_blocks_shield_process_unknown_and_keyword() {
        let g = PrivacyGuard::new(["1password.exe", "keepass"], ["incognito"]);
        assert_eq!(g.check_window("notepad.exe", "Notes"), (false, None));
        assert!(g.check_window("C:\\Apps\\1Pass\u{200B}word.exe", "Vault").0);
        assert!(g.check_window("unknown.exe", "Anything").0);
        assert!(g.check_window("chrome.exe", "New Tab - Incognito").0);
        g.set_manual_shield(true);
        assert!(g.check_window("notepad.exe", "Notes").0);
    }
}
