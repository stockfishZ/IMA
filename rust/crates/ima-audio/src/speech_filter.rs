//! Streaming speech filter & sentence chunker matching `ima/audio/speech_filter.py`.
//!
//! LaTeX math conversion stays injectable via callback/pre-pass so `ima-audio`
//! has zero dependency on `ima/formatting.py`.

use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;

const ESCAPED_DOLLAR_SENTINEL: &str = "\x00DOLLAR\x00";
const TERMINAL: &[char] = &['.', '!', '?', ':', ';', '…'];
const ABBREVS: &[&str] = &[
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.", "etc.", "e.g.", "i.e.",
    "fig.", "no.", "inc.", "ltd.", "approx.",
];
const DANGLING_STOPWORDS: &[&str] = &[
    "the", "a", "an", "to", "of", "in", "for", "and", "or", "but", "with", "on", "at", "my",
    "your", "our", "his", "her", "their", "is", "are", "was", "were", "be", "been", "that", "this",
    "these", "those", "which", "who", "if", "so", "as", "by", "from", "into", "about", "not",
];
const MATH_HOLD_SIGNAL: &[char] = &['\\', '^', '_', '{', '}', '=', '+', '×', '±', '<', '>', '≤', '≥', '≈', '≠', '÷', '·'];

fn fence_open_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s{0,3}(`{3,}|~{3,})").unwrap())
}
fn spice_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*\.(?:param|params|ac|dc|tran|op|noise|tf|four|step|meas|measure|model|subckt|ends|end|include|inc|lib|func|global|ic|nodeset|options|option|temp|save|probe|backanno|wave|savebias)\b.*$").unwrap()
    })
}
fn table_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^\s*\|.*$|^\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$").unwrap()
    })
}
fn hrule_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$").unwrap())
}
fn heading_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$").unwrap())
}
fn quote_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(?:>\s?)+").unwrap())
}
fn list_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+(?!\[)").unwrap())
}
fn image_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"!\[[^\]]*\]\([^)]*\)").unwrap())
}
fn link_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\[([^\]]+)\]\([^)]*\)").unwrap())
}
fn url_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)(?:https?://|ftp://|www\.)[^\s<>()\[\]]+").unwrap())
}
fn html_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)</?(?:a|b|blockquote|br|code|del|div|em|h[1-6]|hr|i|img|ins|kbd|li|mark|ol|p|pre|q|s|small|span|strong|sub|sup|table|tbody|td|th|thead|tr|u|ul)\b[^>]*>",
        )
        .unwrap()
    })
}
fn inline_code_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"(`+)(.+?)\1").unwrap())
}
fn simple_id_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/µμΩ%]{0,23}$").unwrap())
}
fn bold_italic_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r"(\*{1,3})(?=\S)(.+?)(?<=\S)\1|(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\3(?!\w)")
            .unwrap()
    })
}
fn trailing_math_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"(?<!\\)(?:\$\$|\\[()\[\]]|\$)\s*$").unwrap())
}
fn stray_markup_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(\$\$|\*{1,}|~~|\||\\[()\[\]])").unwrap())
}
fn arrow_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s*(?:→|⟶|⇒|-{1,2}>|=>)\s*").unwrap())
}
fn spaces_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").unwrap())
}
fn space_punct_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+([,.;:!?])").unwrap())
}
fn word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\w").unwrap())
}

fn is_closing_fence(stripped: &str, fence: &str) -> bool {
    let ch = fence.chars().next().unwrap_or('`');
    stripped.len() >= fence.len() && stripped.chars().all(|c| c == ch)
}

pub fn strip_fenced_blocks(text: &str) -> String {
    let norm = text.replace("\r\n", "\n").replace('\r', "\n");
    let mut out = Vec::new();
    let mut fence: Option<String> = None;
    for line in norm.split('\n') {
        let stripped = line.trim();
        if let Some(ref f) = fence {
            if is_closing_fence(stripped, f) {
                fence = None;
            }
            continue;
        }
        if let Some(m) = fence_open_re().captures(line) {
            let marker = m[1].to_string();
            let rest = line[m.get(0).unwrap().end()..].trim();
            if rest.len() >= marker.len() && rest.ends_with(&marker) {
                continue;
            }
            fence = Some(marker);
            continue;
        }
        out.push(line);
    }
    out.join("\n")
}

fn ensure_sentence_end(line: &str) -> String {
    if line.chars().last().is_some_and(|c| TERMINAL.contains(&c)) {
        line.to_string()
    } else {
        format!("{line}.")
    }
}

/// Core speech filter (expects caller to have already run LaTeX math conversion if desired).
pub fn filter_for_speech_core(text: &str) -> String {
    if text.trim().is_empty() {
        return String::new();
    }
    let unfenced = strip_fenced_blocks(text);
    let protected = unfenced.replace(r"\$", ESCAPED_DOLLAR_SENTINEL);
    let mut blocks: Vec<String> = Vec::new();
    let mut para: Vec<String> = Vec::new();

    let flush = |para: &mut Vec<String>, blocks: &mut Vec<String>| {
        if !para.is_empty() {
            blocks.push(para.join(" "));
            para.clear();
        }
    };

    for raw in protected.split('\n') {
        if raw.trim().is_empty()
            || spice_re().is_match(raw)
            || table_re().is_match(raw)
            || hrule_re().is_match(raw).unwrap_or(false)
        {
            flush(&mut para, &mut blocks);
            continue;
        }
        let mut is_block = false;
        let mut line = raw.to_string();
        if quote_re().is_match(&line) {
            is_block = true;
            line = quote_re().replace(&line, "").into_owned();
        }
        if let Some(caps) = heading_re().captures(&line) {
            is_block = true;
            line = caps[1].to_string();
        } else if list_re().is_match(&line).unwrap_or(false) {
            is_block = true;
            line = list_re().replace(&line, "").into_owned();
        }
        line = image_re().replace_all(&line, "").into_owned();
        line = link_re().replace_all(&line, "$1").into_owned();
        line = url_re().replace_all(&line, "").into_owned();
        line = html_re().replace_all(&line, "").into_owned();
        line = inline_code_re()
            .replace_all(&line, |caps: &fancy_regex::Captures| {
                let inner = caps.get(2).map(|m| m.as_str().trim()).unwrap_or("");
                if !inner.starts_with('.') && simple_id_re().is_match(inner) {
                    inner.to_string()
                } else {
                    String::new()
                }
            })
            .into_owned();
        line = bold_italic_re()
            .replace_all(&line, |caps: &fancy_regex::Captures| {
                caps.get(2)
                    .or_else(|| caps.get(4))
                    .map(|m| m.as_str().to_string())
                    .unwrap_or_default()
            })
            .into_owned();
        line = trailing_math_re().replace_all(&line, "").into_owned();
        line = stray_markup_re().replace_all(&line, "").into_owned();
        line = line.replace(ESCAPED_DOLLAR_SENTINEL, "$");
        line = arrow_re().replace_all(&line, " to ").into_owned();
        line = spaces_re().replace_all(&line, " ").trim().to_string();
        line = space_punct_re().replace_all(&line, "$1").into_owned();

        if line.is_empty() || !word_re().is_match(&line) {
            continue;
        }
        if is_block {
            flush(&mut para, &mut blocks);
            blocks.push(ensure_sentence_end(&line));
        } else {
            para.push(line);
        }
    }
    flush(&mut para, &mut blocks);
    spaces_re().replace_all(&blocks.join(" "), " ").trim().to_string()
}

pub fn is_safe_split_prefix(prefix: &str) -> bool {
    let mut in_code: Option<usize> = None;
    let mut in_math: Option<&'static str> = None;
    let mut math_start_idx: usize = 0;
    let mut bold_count = 0usize;
    let mut bracket_depth = 0i32;
    let mut paren_after_bracket = 0i32;

    for raw_line in prefix.split('\n') {
        let line = if let Ok(true) = list_re().is_match(raw_line) {
            list_re().replace(raw_line, "").into_owned()
        } else {
            raw_line.to_string()
        };
        let chars: Vec<char> = line.chars().collect();
        let n = chars.len();
        let mut i = 0usize;
        while i < n {
            if chars[i] == '\\' && i + 1 < n {
                let next = chars[i + 1];
                if in_code.is_none() && in_math.is_none() && (next == '(' || next == '[') {
                    in_math = Some(if next == '(' { r"\)" } else { r"\]" });
                    math_start_idx = i + 2;
                    i += 2;
                    continue;
                }
                if in_math == Some(r"\)") && next == ')' {
                    in_math = None;
                    i += 2;
                    continue;
                }
                if in_math == Some(r"\]") && next == ']' {
                    in_math = None;
                    i += 2;
                    continue;
                }
                i += 2;
                continue;
            }
            if chars[i] == '`' {
                let mut run = 0usize;
                while i + run < n && chars[i + run] == '`' {
                    run += 1;
                }
                match in_code {
                    None if in_math.is_none() => in_code = Some(run),
                    Some(open) if open == run => in_code = None,
                    _ => {}
                }
                i += run;
                continue;
            }
            if in_code.is_some() {
                i += 1;
                continue;
            }
            if chars[i] == '$' {
                if i + 1 < n && chars[i + 1] == '$' {
                    if in_math.is_none() {
                        in_math = Some("$$");
                        math_start_idx = i + 2;
                    } else if in_math == Some("$$") {
                        in_math = None;
                    }
                    i += 2;
                    continue;
                }
                if in_math.is_none() {
                    if i + 1 < n && !chars[i + 1].is_whitespace() && chars[i + 1] != '$' {
                        in_math = Some("$");
                        math_start_idx = i + 1;
                    }
                } else if in_math == Some("$") {
                    in_math = None;
                }
                i += 1;
                continue;
            }
            if in_math.is_some() {
                i += 1;
                continue;
            }
            if chars[i] == '*' && i + 1 < n && chars[i + 1] == '*' {
                bold_count += 1;
                i += 2;
                continue;
            }
            if chars[i] == '[' {
                bracket_depth += 1;
            } else if chars[i] == ']' {
                if bracket_depth > 0 {
                    bracket_depth -= 1;
                }
                if i + 1 < n && chars[i + 1] == '(' {
                    paren_after_bracket += 1;
                    i += 2;
                    continue;
                }
            } else if chars[i] == ')' && paren_after_bracket > 0 {
                paren_after_bracket -= 1;
            }
            i += 1;
        }
        if in_math == Some("$") {
            let tail: String = chars[math_start_idx.min(n)..].iter().collect();
            if tail.chars().any(|c| MATH_HOLD_SIGNAL.contains(&c)) || !tail.chars().any(char::is_whitespace) {
                return false;
            }
            in_math = None;
        }
    }
    if in_math.is_some() {
        return false;
    }
    in_code.is_none() && (bold_count % 2 == 0) && bracket_depth == 0 && paren_after_bracket == 0
}

pub fn is_known_abbrev(word: &str) -> bool {
    let low = word.to_lowercase();
    ABBREVS.contains(&low.as_str())
}

pub fn is_dangling_stopword(word: &str) -> bool {
    let low = word
        .trim_end_matches([',', '.', ';', ':', '!', '?', '"', '\'', ')'])
        .to_lowercase();
    DANGLING_STOPWORDS.contains(&low.as_str())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn filters_code_spice_urls_and_emphasis() {
        let md = "Intro text.\n```python\nprint(1)\n```\n.tran 1m\nSee **R2** at https://example.com.";
        assert_eq!(filter_for_speech_core(md), "Intro text. See R2 at");
    }

    #[test]
    fn safe_split_prefix_respects_code_math_bold_and_links() {
        assert!(!is_safe_split_prefix("Here is `code"));
        assert!(is_safe_split_prefix("Here is `code` done."));
        assert!(!is_safe_split_prefix("See **bold"));
        assert!(is_safe_split_prefix("See **bold** word."));
        assert!(!is_safe_split_prefix("Open [link](https://"));
        assert!(is_safe_split_prefix("Open [link](https://a.com)."));
        assert!(!is_safe_split_prefix("Value $$x + y"));
        assert!(is_safe_split_prefix("Price is $5 and ok."));
    }
}
