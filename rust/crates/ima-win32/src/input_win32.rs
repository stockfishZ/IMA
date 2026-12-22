//! Win32 SendInput geometry, hotkey parsing, UTF-16 key units, and VK label helpers.
//! Exact behavioral port of the pure helpers in `ima/actions/input_win32.py` & `kill_switch.py`.

pub const IMA_EVENT_TAG: u64 = 0x494D_4131;
pub const VK_TAB: u32 = 0x09;
pub const VK_RETURN: u32 = 0x0D;
pub const VK_F12: u32 = 0x7B;
pub const VK_PAUSE: u32 = 0x13;

#[cfg(windows)]
const _: () = assert!(
    std::mem::size_of::<windows_sys::Win32::UI::Input::KeyboardAndMouse::INPUT>() == 40
);

/// Map virtual-desktop pixel `(x, y)` into `[0, 65535]` for `SendInput` `ABSOLUTE | VIRTUALDESK`.
pub fn normalize_virtual_desktop(x: i64, y: i64, vx: i64, vy: i64, vw: i64, vh: i64) -> (i64, i64) {
    let denom_x = (vw - 1).max(1) as f64;
    let denom_y = (vh - 1).max(1) as f64;
    let nx = (((x - vx) as f64 * 65535.0) / denom_x).round_ties_even() as i64;
    let ny = (((y - vy) as f64 * 65535.0) / denom_y).round_ties_even() as i64;
    (nx.clamp(0, 65535), ny.clamp(0, 65535))
}

fn named_key(token: &str) -> Option<(u32, bool)> {
    let low = token.to_lowercase();
    let res = match low.as_str() {
        "ctrl" | "control" => (0x11, false),
        "lctrl" => (0xA2, false),
        "rctrl" => (0xA3, true),
        "alt" | "menu" => (0x12, false),
        "lalt" => (0xA4, false),
        "ralt" => (0xA5, true),
        "shift" => (0x10, false),
        "lshift" => (0xA0, false),
        "rshift" => (0xA1, true),
        "win" | "super" | "lwin" => (0x5B, true),
        "rwin" => (0x5C, true),
        "enter" | "return" => (0x0D, false),
        "tab" => (0x09, false),
        "esc" | "escape" => (0x1B, false),
        "space" | "spacebar" => (0x20, false),
        "backspace" | "bs" => (0x08, false),
        "delete" | "del" => (0x2E, true),
        "insert" | "ins" => (0x2D, true),
        "capslock" | "caps" => (0x14, false),
        "printscreen" | "prtsc" => (0x2C, true),
        "apps" | "contextmenu" => (0x5D, true),
        "up" => (0x26, true),
        "down" => (0x28, true),
        "left" => (0x25, true),
        "right" => (0x27, true),
        "home" => (0x24, true),
        "end" => (0x23, true),
        "pgup" | "pageup" | "page_up" => (0x21, true),
        "pgdn" | "pagedown" | "page_down" => (0x22, true),
        ";" | "semicolon" => (0xBA, false),
        "=" | "+" | "equal" | "equals" | "plus" => (0xBB, false),
        "," | "comma" => (0xBC, false),
        "-" | "minus" | "dash" => (0xBD, false),
        "." | "period" | "dot" => (0xBE, false),
        "/" | "slash" => (0xBF, false),
        "`" | "grave" | "backtick" | "tilde" => (0xC0, false),
        "[" | "lbracket" => (0xDB, false),
        "\\" | "backslash" => (0xDC, false),
        "]" | "rbracket" => (0xDD, false),
        "'" | "quote" | "apostrophe" => (0xDE, false),
        other => {
            if let Some(rest) = other.strip_prefix('f') {
                if let Ok(num) = rest.parse::<u32>() {
                    if (1..=12).contains(&num) {
                        return Some((0x6F + num, false));
                    }
                }
            }
            let mut chars = other.chars();
            if let (Some(ch), None) = (chars.next(), chars.next()) {
                if ch.is_ascii_lowercase() {
                    return Some((ch as u32 - 32, false));
                }
                if ch.is_ascii_digit() {
                    return Some((ch as u32, false));
                }
            }
            return None;
        }
    };
    Some(res)
}

fn split_hotkey_string(spec: &str) -> Result<Vec<String>, String> {
    let chars: Vec<char> = spec.chars().collect();
    let n = chars.len();
    let mut i = 0usize;
    let mut parts: Vec<String> = Vec::new();
    while i < n {
        while i < n && chars[i].is_whitespace() {
            i += 1;
        }
        if i >= n {
            break;
        }
        if chars[i] == '+' {
            parts.push("+".to_string());
            i += 1;
            while i < n && chars[i].is_whitespace() {
                i += 1;
            }
            if i < n {
                if chars[i] == '+' {
                    i += 1;
                    while i < n && chars[i].is_whitespace() {
                        i += 1;
                    }
                    if i >= n {
                        return Err(format!("Trailing '+' in hotkey spec: {spec:?}"));
                    }
                } else {
                    return Err(format!("Invalid hotkey spec: {spec:?}"));
                }
            }
        } else {
            let start = i;
            while i < n && chars[i] != '+' {
                i += 1;
            }
            let token: String = chars[start..i].iter().collect();
            let token = token.trim();
            if token.is_empty() {
                return Err(format!("Invalid hotkey spec: {spec:?}"));
            }
            parts.push(token.to_string());
            if i < n && chars[i] == '+' {
                i += 1;
                while i < n && chars[i].is_whitespace() {
                    i += 1;
                }
                if i >= n {
                    return Err(format!("Trailing '+' in hotkey spec: {spec:?}"));
                }
            }
        }
    }
    Ok(parts)
}

pub fn parse_hotkey_spec_str(spec: &str) -> Result<Vec<(u32, bool)>, String> {
    let trimmed = spec.trim();
    if trimmed.is_empty() {
        return Err(format!("Empty hotkey spec: {spec:?}"));
    }
    let parts = split_hotkey_string(trimmed)?;
    parse_hotkey_tokens(&parts)
}

pub fn parse_hotkey_tokens(parts: &[String]) -> Result<Vec<(u32, bool)>, String> {
    if parts.is_empty() {
        return Err("Empty hotkey spec".to_string());
    }
    let mut out = Vec::with_capacity(parts.len());
    for raw in parts {
        let tok = raw.trim();
        if tok.is_empty() {
            return Err(format!("Empty hotkey token in {parts:?}"));
        }
        match named_key(tok) {
            Some(pair) => out.push(pair),
            None => return Err(format!("Unknown hotkey token: {tok:?}")),
        }
    }
    Ok(out)
}

/// Split text into `(unit_str, optional_vk)` collapsing CRLF to a single `VK_RETURN`.
pub fn utf16_key_units(text: &str) -> Vec<(String, Option<u32>)> {
    let mut out = Vec::new();
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\r' {
            if chars.peek() == Some(&'\n') {
                chars.next();
            }
            out.push(("\n".to_string(), Some(VK_RETURN)));
        } else if ch == '\n' {
            out.push(("\n".to_string(), Some(VK_RETURN)));
        } else if ch == '\t' {
            out.push(("\t".to_string(), Some(VK_TAB)));
        } else {
            out.push((ch.to_string(), None));
        }
    }
    out
}

pub fn format_vk_label(vk: u32) -> String {
    match vk {
        VK_F12 => "F12".to_string(),
        VK_PAUSE => "Pause".to_string(),
        0x70..=0x87 => format!("F{}", vk - 0x6F),
        0x30..=0x39 | 0x41..=0x5A => char::from_u32(vk).map(|c| c.to_string()).unwrap_or_default(),
        other => format!("VK_0x{other:02X}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktop_norm_and_hotkey_spec() {
        assert_eq!(normalize_virtual_desktop(-1920, 0, -1920, 0, 3840, 1080), (0, 0));
        assert_eq!(normalize_virtual_desktop(1919, 1079, -1920, 0, 3840, 1080), (65535, 65535));
        assert_eq!(
            parse_hotkey_spec_str("Ctrl++").unwrap(),
            vec![(0x11, false), (0xBB, false)]
        );
        assert!(parse_hotkey_spec_str("Ctrl+").is_err());
        assert!(parse_hotkey_spec_str("Ctrl+NonExistentKey").is_err());
    }

    #[test]
    fn key_units_collapse_crlf_and_preserve_emoji() {
        let units = utf16_key_units("a\r\n\tb\nc\rd😀");
        assert_eq!(units.len(), 9);
        assert_eq!(units[1], ("\n".into(), Some(VK_RETURN)));
        assert_eq!(units[2], ("\t".into(), Some(VK_TAB)));
        assert_eq!(units[8], ("😀".into(), None));
        assert_eq!(format_vk_label(VK_F12), "F12");
        assert_eq!(format_vk_label(VK_PAUSE), "Pause");
    }
}
