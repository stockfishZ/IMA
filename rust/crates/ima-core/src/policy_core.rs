//! Deterministic Tier-3 safety primitives, de-obfuscation, hotkey & path checks.
//! Exact behavioral port of the pure screening core in `ima/actions/policy.py`.

use std::collections::HashSet;
use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;

pub const MAX_PAYLOAD_CHARS: usize = 65_536;

pub const SAFE_AUTO_OPEN_APPS: &[&str] = &[
    "notepad",
    "calc",
    "calculator",
    "explorer",
    "mspaint",
    "paint",
    "code",
    "vscode",
];

pub const ADMIN_CONSOLE_EXES: &[&str] = &[
    "taskmgr.exe",
    "regedit.exe",
    "regedt32.exe",
    "mmc.exe",
    "diskpart.exe",
    "secpol.msc",
    "gpedit.msc",
    "consent.exe",
    "credentialuibroker.exe",
];

pub const SAFE_NAV_HOTKEYS: &[&str] = &[
    "tab",
    "shift+tab",
    "esc",
    "escape",
    "up",
    "down",
    "left",
    "right",
    "home",
    "end",
    "pgup",
    "pageup",
    "pgdn",
    "pagedown",
    "ctrl+f",
    "ctrl+tab",
    "ctrl+shift+tab",
];

pub const TURBO_SAFE_EDIT_KEYS: &[&str] = &[
    "enter",
    "return",
    "space",
    "backspace",
    "ctrl+a",
    "ctrl+c",
    "ctrl+z",
    "ctrl+y",
    "ctrl+s",
    "ctrl+x",
];

const MODIFIER_ORDER: &[&str] = &["ctrl", "alt", "shift", "win"];

fn deobf_quote_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r#"(?<=[A-Za-z0-9_-])["'](?=[A-Za-z0-9_-])"#).expect("valid quote re")
    })
}

fn deobf_esc_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"[`^](?=[A-Za-z0-9_.-])").expect("valid esc re"))
}

fn ws_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").expect("valid ws re"))
}

fn shell_wrapper_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:cmd(?:\.exe)?\s+/c|(?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*-(?:command|c)|(?:bash|sh|wsl)(?:\.exe)?\s+-c|python(?:\.exe)?\s+-c)\s+(.+)",
        )
        .expect("valid wrapper re")
    })
}

fn risky_control_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)\b(?:send|submit|buy|pay|purchase|checkout|order|transfer|delete|remove|uninstall|format|erase|destroy|wipe|sign\s*in|log\s*in|authorize|grant|allow|revoke|apply|reset|confirm|publish|deploy|post|reply\s*all)\b",
        )
        .expect("valid risky re")
    })
}

fn benign_search_label_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:submit|confirm|apply|send)\s+(?:the\s+)?(?:(?:google|web|youtube|browser|page)\s+)?(?:search|query|url|address|location|filter|lookup)(?:\s+(?:bar|box|query|field|input))?\s*$",
        )
        .expect("valid benign search re")
    })
}

fn password_field_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)\b(?:password|passcode|passphrase|pin\s+code|one[- ]time\s+code|2fa|otp|cvv|secret\s+key)\b",
        )
        .expect("valid password re")
    })
}

fn tier3_patterns() -> &'static Vec<(&'static str, FancyRegex)> {
    static PATS: OnceLock<Vec<(&'static str, FancyRegex)>> = OnceLock::new();
    PATS.get_or_init(|| {
        vec![
            (
                "Windows system directory access",
                FancyRegex::new(
                    r"(?i)(?:[a-z]:[\\/]+windows\b|\\\\\.[\\/]+[a-z]:[\\/]+windows\b|[\\/]mnt[\\/][a-z][\\/]+windows\b|%windir%|%systemroot%|\$env:windir|\$env:systemroot|\[environment\]::systemdirectory\b)",
                ).unwrap(),
            ),
            (
                "Windows registry modification",
                FancyRegex::new(
                    r"(?i)(?:^|[;&|(\s])(?:reg(?:\.exe)?\s+(?:add|delete|import|restore|load|unload|save|copy)|regedit(?:\.exe)?\b|(?:set|new|remove|clear|get)-itemproperty\b[^;\n]*\bhk(?:lm|cu|cr|u|cc):?|(?:set|new|remove|clear)-item\b[^;\n]*\bhk(?:lm|cu|cr|u|cc):\\|\bregistry::hkey_|\[microsoft\.win32\.registry\]|\bhk(?:lm|cu|cr|u|cc):\\)",
                ).unwrap(),
            ),
            (
                "Disk/partition/boot administration tool",
                FancyRegex::new(
                    r"(?i)(?:^|[;&|(\s])(?:diskpart|bcdedit|format-volume|clear-disk|initialize-disk|vssadmin\s+delete\s+shadows|cipher\s+/w:|format(?:\.com|\.exe)?\s+[a-z]:)",
                ).unwrap(),
            ),
            (
                "SSH keys or credential store access",
                FancyRegex::new(
                    r#"(?i)(?:[\\/~\s"']\.ssh(?:[\\/]|$)|\bid_rsa\b|\bid_ed25519\b|appData[\\/]local[\\/](?:google[\\/]chrome|microsoft[\\/]edge|braveSoftware|mozilla)[\\/].*(?:cookies|login\s+data|logins\.json|key4\.db)|[\\/]user\s+data[\\/][^;\n]*[\\/](?:cookies|login\s+data)|\.aws[\\/]credentials\b|\bcmdkey(?:\.exe)?\b|(?:^|[;&|(\s])(?:get-childitem|gci|dir|ls)\s+env:(?:[\\/a-z0-9_*?]+)?(?=$|[\s;|&)])|\$env:localappdata\b|\bdpapi\b)"#,
                ).unwrap(),
            ),
            (
                ".env secret file access",
                FancyRegex::new(
                    r#"(?i)(?:^|[\s"'\\/])\.env(?:\.[a-z0-9_*-]+)?(?=$|[\s"'\\/;])"#,
                ).unwrap(),
            ),
            (
                "Privilege elevation attempt",
                FancyRegex::new(
                    r"(?i)(?:^|[;&|(\s])(?:runas(?:\.exe)?|sudo)\b|-verb\s+runas\b",
                ).unwrap(),
            ),
            (
                "Encoded or obfuscated payload execution",
                FancyRegex::new(
                    r"(?i)(?:-(?:ec|enc|enco|encodedcommand)\b|(?:powershell|pwsh)(?:\.exe)?\b[^;\n]*\s-e(?:n)?\b|\[convert\]::frombase64string\b)",
                ).unwrap(),
            ),
            (
                "Download-and-execute / pipe-to-shell",
                FancyRegex::new(
                    r"(?i)(?:\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^|\n]*\|\s*(?:sh|bash|zsh|pwsh|powershell|cmd|iex|invoke-expression)\b|\b(?:iex|invoke-expression)\b[^\n;]*(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring|downloaddata|net\.webclient)|\bcertutil(?:\.exe)?\b[^;\n]*-urlcache\b|\bbitsadmin(?:\.exe)?\b[^;\n]*/transfer\b)",
                ).unwrap(),
            ),
            (
                "Programmatic recursive directory delete or mirror",
                FancyRegex::new(
                    r"(?i)(?:\[system\.io\.directory\]::delete\b|\bshutil\.rmtree\b|\brobocopy(?:\.exe)?\b[^;\n]*/mir\b)",
                ).unwrap(),
            ),
        ]
    })
}

pub fn deobfuscate(cmd: &str) -> String {
    let mut text = cmd.trim().replace("\"\"", "").replace("''", "");
    text = deobf_quote_re().replace_all(&text, "").into_owned();
    text = deobf_esc_re().replace_all(&text, "").into_owned();
    ws_re().replace_all(&text, " ").into_owned()
}

pub fn is_safe_auto_open_app(raw_app: &str) -> bool {
    let s = raw_app.trim();
    if s.is_empty() {
        return false;
    }
    if s.chars().any(|ch| {
        ch.is_whitespace()
            || matches!(
                ch,
                '&' | '|' | ';' | '`' | '$' | '>' | '<' | '\n' | '\r' | '/' | '\\' | ':' | '"' | '\'' | '%' | '*' | '?'
            )
    }) {
        return false;
    }
    let low = s.to_lowercase();
    let stem = low.strip_suffix(".exe").unwrap_or(&low);
    SAFE_AUTO_OPEN_APPS.contains(&stem)
}

pub fn is_admin_console_exe(process_name: &str) -> bool {
    let replaced = process_name.replace('/', "\\");
    let base = replaced
        .rsplit('\\')
        .next()
        .unwrap_or("")
        .trim()
        .to_lowercase();
    if base.is_empty() {
        return false;
    }
    if ADMIN_CONSOLE_EXES.contains(&base.as_str()) {
        return true;
    }
    if !base.contains('.') {
        let with_exe = format!("{base}.exe");
        return ADMIN_CONSOLE_EXES.contains(&with_exe.as_str());
    }
    false
}

pub fn is_risky_control_label(text: &str) -> bool {
    if benign_search_label_re().is_match(text) {
        return false;
    }
    risky_control_re().is_match(text)
}

pub fn is_password_field_label(text: &str) -> bool {
    password_field_re().is_match(text)
}

pub fn normalize_hotkey_parts(parts: &[String]) -> String {
    let mut mods: HashSet<String> = HashSet::new();
    let mut keys: Vec<String> = Vec::new();
    for raw in parts {
        let p = raw.trim().to_lowercase();
        if p.is_empty() {
            continue;
        }
        let canon = match p.as_str() {
            "control" | "ctl" => "ctrl",
            "option" => "alt",
            "windows" | "meta" | "super" | "cmd" => "win",
            other => other,
        };
        if MODIFIER_ORDER.contains(&canon) {
            mods.insert(canon.to_string());
        } else {
            keys.push(canon.to_string());
        }
    }
    let mut out: Vec<String> = MODIFIER_ORDER
        .iter()
        .filter(|m| mods.contains(**m))
        .map(|m| (*m).to_string())
        .collect();
    out.extend(keys);
    out.join("+")
}

pub fn match_tier3_pattern(command: &str) -> Option<&'static str> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut variants: Vec<String> = Vec::new();
    for v in [command.to_string(), deobfuscate(command)] {
        if seen.insert(v.clone()) {
            variants.push(v);
        }
    }
    let wrapper = shell_wrapper_re();
    for _ in 0..4 {
        let mut added = false;
        let snapshot = variants.clone();
        for v in snapshot {
            if let Some(caps) = wrapper.captures(&v) {
                if let Some(m) = caps.get(1) {
                    let inner = m.as_str().trim().trim_matches(['"', '\'']);
                    for cand in [inner.to_string(), deobfuscate(inner)] {
                        if !cand.is_empty() && seen.insert(cand.clone()) {
                            variants.push(cand);
                            added = true;
                        }
                    }
                }
            }
        }
        if !added {
            break;
        }
    }
    let pats = tier3_patterns();
    for v in &variants {
        for (reason, re) in pats {
            if re.is_match(v).unwrap_or(false) {
                return Some(*reason);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deobfuscates_quotes_carets_and_backticks() {
        assert_eq!(deobfuscate("r\"e\"g a`d^d HKLM\\Software"), "reg add HKLM\\Software");
    }

    #[test]
    fn catches_tier3_obfuscated_and_wrapped() {
        assert!(match_tier3_pattern("cmd /c r^e^g add HKLM\\Software").is_some());
        assert!(match_tier3_pattern("Get-ChildItem env:").is_some());
        assert!(match_tier3_pattern("cat .env.local").is_some());
        assert!(match_tier3_pattern("echo hello world").is_none());
    }

    #[test]
    fn normalizes_hotkeys_and_admin_exes() {
        let parts = vec!["Option".into(), "Control".into(), "Tab".into()];
        assert_eq!(normalize_hotkey_parts(&parts), "ctrl+alt+tab");
        assert!(is_admin_console_exe("C:\\Windows\\System32\\taskmgr.exe"));
        assert!(is_admin_console_exe("regedit"));
        assert!(!is_admin_console_exe("notepad.exe"));
        assert!(is_safe_auto_open_app("notepad.exe"));
        assert!(!is_safe_auto_open_app("notepad.exe && calc"));
    }
}
