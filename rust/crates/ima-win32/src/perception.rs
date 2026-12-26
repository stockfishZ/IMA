//! Native Windows perception: z-order window enumeration, MSAA/UIA nudge,
//! persistent COM STA UI Automation worker with server-side OrCondition filtering,
//! cached control state/redacted values, and local WinRT `Windows.Media.Ocr`.

use std::collections::HashSet;
use std::time::Instant;

pub const DEFAULT_MAX_VISITED: usize = 2000;
pub const DEFAULT_MAX_ITEMS: usize = 250;
pub const MAX_STATIC_TEXT_ITEMS: usize = 30;
pub const DEFAULT_TIMEOUT_MS: f64 = 250.0;
pub const MAX_NAME_LEN: usize = 80;
pub const MAX_VALUE_LEN: usize = 35;

const UIA_TEXT_CONTROL_TYPE: i32 = 50020;

/// Interactive control types queried via server-side UIA `OrCondition`.
pub const INTERACTIVE_CONTROL_TYPES: &[i32] = &[
    50000, // Button
    50002, // CheckBox
    50003, // ComboBox
    50004, // Edit
    50005, // Hyperlink
    50007, // ListItem
    50011, // MenuItem
    50013, // RadioButton
    50019, // TabItem
    50024, // TreeItem
    50031, // SplitButton
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowSnapshot {
    pub hwnd: isize,
    pub title: String,
    pub process_name: String,
    pub rect: (i32, i32, i32, i32),
    pub z_index: usize,
    pub is_minimized: bool,
    pub is_cloaked: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UiSnapshotItem {
    pub role: String,
    pub name: String,
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
    pub is_static: bool,
    pub focused: bool,
    pub is_enabled: bool,
    pub checked: Option<bool>,
    pub value: String,
    pub source: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OcrSpan {
    pub text: String,
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

// ------------------------------------------------------------- pure helpers ---

/// UIA control-type id -> role label (same map as `ima/vision/ui_elements.py`).
pub fn role_name(control_type: i32) -> &'static str {
    match control_type {
        50000 => "Button",
        50001 => "Calendar",
        50002 => "CheckBox",
        50003 => "ComboBox",
        50004 => "Edit",
        50005 => "Hyperlink",
        50006 => "Image",
        50007 => "ListItem",
        50008 => "List",
        50009 => "Menu",
        50010 => "MenuBar",
        50011 => "MenuItem",
        50012 => "ProgressBar",
        50013 => "RadioButton",
        50014 => "ScrollBar",
        50015 => "Slider",
        50016 => "Spinner",
        50017 => "StatusBar",
        50018 => "Tab",
        50019 => "TabItem",
        50020 => "Text",
        50021 => "ToolBar",
        50022 => "ToolTip",
        50023 => "Tree",
        50024 => "TreeItem",
        50031 => "SplitButton",
        _ => "Control",
    }
}

/// Interactive control types kept by default (mirrors `_UIA_INTERACTIVE_ROLES`).
pub fn is_interactive_role(control_type: i32) -> bool {
    matches!(
        control_type,
        50000 | 50002 | 50003 | 50004 | 50005 | 50007 | 50011 | 50013 | 50019 | 50024 | 50031
    )
}

/// Control types whose non-password text value may be cached and surfaced.
pub fn is_editable_control_type(control_type: i32) -> bool {
    matches!(control_type, 50003 | 50004)
}

/// Exact list of UIA control types placed into the server-side `OrCondition`.
pub fn snapshot_control_types(include_static_text: bool) -> Vec<i32> {
    let mut types = Vec::with_capacity(INTERACTIVE_CONTROL_TYPES.len() + usize::from(include_static_text));
    types.extend_from_slice(INTERACTIVE_CONTROL_TYPES);
    if include_static_text {
        types.push(UIA_TEXT_CONTROL_TYPE);
    }
    types
}

pub fn rect_nonzero(rect: (i32, i32, i32, i32)) -> bool {
    rect.2 > rect.0 && rect.3 > rect.1
}

pub fn basename(path: &str) -> String {
    path.rsplit(['\\', '/']).next().unwrap_or("").to_string()
}

pub fn is_shell_class(class_name: &str) -> bool {
    matches!(
        class_name.trim().to_ascii_lowercase().as_str(),
        "progman" | "workerw" | "shell_traywnd"
    )
}

pub fn sanitize_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let collapsed = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() > MAX_NAME_LEN {
        let mut out: String = collapsed.chars().take(MAX_NAME_LEN - 1).collect();
        while out.ends_with(' ') {
            out.pop();
        }
        out.push('…');
        out
    } else {
        collapsed
    }
}

/// Heuristic defense-in-depth check for sensitive field labels (supplementing `IsPassword`).
pub fn is_sensitive_field_name(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    const NEEDLES: &[&str] = &[
        "password",
        "passwd",
        "passcode",
        "passphrase",
        "secret",
        "api key",
        "apikey",
        "api_key",
        "access token",
        "auth token",
        "private key",
        "credit card",
        "card number",
        "cvv",
        "cvc",
        "security code",
        "ssn",
        "social security",
        "one-time",
        "otp",
        "2fa",
        "pin code",
        "enter pin",
    ];
    if NEEDLES.iter().any(|k| low.contains(k)) {
        return true;
    }
    low.split(|c: char| !c.is_ascii_alphanumeric())
        .any(|tok| matches!(tok, "pin" | "pwd" | "token" | "totp"))
}

fn looks_like_secret_value(val: &str) -> bool {
    let trimmed = val.trim();
    if trimmed.is_empty() {
        return false;
    }
    let low = trimmed.to_ascii_lowercase();
    if low.starts_with("sk-")
        || low.starts_with("ghp_")
        || low.starts_with("gho_")
        || low.starts_with("ghu_")
        || low.starts_with("github_pat_")
        || low.starts_with("aiza")
        || low.starts_with("xoxb-")
        || low.starts_with("xoxp-")
        || low.starts_with("bearer ")
        || low.starts_with("basic ")
        || low.starts_with("eyj")
        || low.contains("-----begin ")
    {
        return true;
    }
    // Bullet/masked password echo characters
    if trimmed.chars().all(|c| matches!(c, '•' | '*' | '●')) && trimmed.chars().count() >= 3 {
        return true;
    }
    // Credit card / long sensitive digit sequence (13..=19 digits)
    let digit_count = trimmed.chars().filter(|c| c.is_ascii_digit()).count();
    let only_card_chars = trimmed
        .chars()
        .all(|c| c.is_ascii_digit() || c == ' ' || c == '-');
    if only_card_chars && (13..=19).contains(&digit_count) {
        return true;
    }
    // Single dense high-entropy token (e.g. API key / hex secret >= 32 chars, no whitespace)
    if trimmed.len() >= 32 && !trimmed.chars().any(char::is_whitespace) {
        let has_alpha = trimmed.chars().any(|c| c.is_ascii_alphabetic());
        let has_digit = trimmed.chars().any(|c| c.is_ascii_digit());
        if has_alpha && has_digit && !low.starts_with("http://") && !low.starts_with("https://") {
            return true;
        }
    }
    false
}

/// Redact secrets and cap non-password editable field values to `max_chars` (<=35).
/// Strictly fail-closed when `is_password` is true or the field label looks sensitive.
pub fn redact_and_truncate_value(
    raw: &str,
    control_name: &str,
    is_password: bool,
    max_chars: usize,
) -> String {
    if is_password || max_chars == 0 || is_sensitive_field_name(control_name) {
        return String::new();
    }
    let cleaned: String = raw
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let collapsed = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.is_empty() {
        return String::new();
    }
    if looks_like_secret_value(&collapsed) {
        return "[REDACTED]".to_string();
    }
    let cap = max_chars.min(MAX_VALUE_LEN);
    if collapsed.chars().count() > cap {
        let take_n = cap.saturating_sub(1);
        let mut out: String = collapsed.chars().take(take_n).collect();
        while out.ends_with(' ') {
            out.pop();
        }
        out.push('…');
        out
    } else {
        collapsed
    }
}

/// Group OCR words into clickable text spans, splitting wide horizontal gaps so
/// separate buttons on the same visual row become independent spans.
pub fn group_ocr_words(words: &[(String, f32, f32, f32, f32)]) -> Vec<OcrSpan> {
    let mut spans: Vec<OcrSpan> = Vec::new();
    let mut cur_text = String::new();
    let mut cur_l: f32 = 0.0;
    let mut cur_t: f32 = 0.0;
    let mut cur_r: f32 = 0.0;
    let mut cur_b: f32 = 0.0;
    let mut has_cur = false;

    let flush = |spans: &mut Vec<OcrSpan>,
                 cur_text: &mut String,
                 cur_l: f32,
                 cur_t: f32,
                 cur_r: f32,
                 cur_b: f32,
                 has_cur: &mut bool| {
        if !*has_cur {
            return;
        }
        let clean = sanitize_name(cur_text);
        let left = cur_l.floor() as i32;
        let top = cur_t.floor() as i32;
        let right = cur_r.ceil() as i32;
        let bottom = cur_b.ceil() as i32;
        if !clean.is_empty() && right > left && bottom > top {
            spans.push(OcrSpan {
                text: clean,
                left,
                top,
                right,
                bottom,
            });
        }
        cur_text.clear();
        *has_cur = false;
    };

    for (raw_word, x, y, w, h) in words {
        if !x.is_finite() || !y.is_finite() || !w.is_finite() || !h.is_finite() {
            continue;
        }
        if *w <= 0.0 || *h <= 0.0 {
            continue;
        }
        let word = sanitize_name(raw_word);
        if word.is_empty() {
            continue;
        }
        let r = *x + *w;
        let b = *y + *h;
        if !has_cur {
            cur_text.push_str(&word);
            cur_l = *x;
            cur_t = *y;
            cur_r = r;
            cur_b = b;
            has_cur = true;
            continue;
        }
        let prev_h = (cur_b - cur_t).max(1.0);
        let prev_cy = 0.5 * (cur_t + cur_b);
        let next_cy = 0.5 * (*y + b);
        let gap = *x - cur_r;
        let split_gap = (prev_h * 2.0).max(36.0);
        if gap > split_gap || gap < -prev_h || (next_cy - prev_cy).abs() > prev_h.max(12.0) {
            flush(&mut spans, &mut cur_text, cur_l, cur_t, cur_r, cur_b, &mut has_cur);
            cur_text.push_str(&word);
            cur_l = *x;
            cur_t = *y;
            cur_r = r;
            cur_b = b;
            has_cur = true;
        } else {
            cur_text.push(' ');
            cur_text.push_str(&word);
            cur_l = cur_l.min(*x);
            cur_t = cur_t.min(*y);
            cur_r = cur_r.max(r);
            cur_b = cur_b.max(b);
        }
    }
    flush(&mut spans, &mut cur_text, cur_l, cur_t, cur_r, cur_b, &mut has_cur);
    spans
}

/// Pure filter for one cached UIA control. Returns `(role, name, is_static)`.
#[allow(clippy::too_many_arguments)]
pub fn accept_ui_control(
    control_type: i32,
    raw_name: &str,
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
    is_password: bool,
    is_offscreen: bool,
    include_static_text: bool,
) -> Option<(&'static str, String, bool)> {
    if is_password || is_offscreen || !rect_nonzero((left, top, right, bottom)) {
        return None;
    }
    let is_static = control_type == UIA_TEXT_CONTROL_TYPE;
    if !is_interactive_role(control_type) && !(include_static_text && is_static) {
        return None;
    }
    let name = sanitize_name(raw_name);
    if name.is_empty() {
        return None;
    }
    Some((role_name(control_type), name, is_static))
}

/// Pure eligibility check for a top-level window candidate.
pub fn window_is_eligible(
    hwnd: isize,
    visible: bool,
    minimized: bool,
    cloaked: bool,
    class_name: &str,
    rect: (i32, i32, i32, i32),
) -> bool {
    hwnd > 0 && visible && !minimized && !cloaked && !is_shell_class(class_name) && rect_nonzero(rect)
}

/// Record `hwnd` in the seen set; false on invalid or duplicate handles.
pub fn accept_hwnd(seen: &mut HashSet<isize>, hwnd: isize) -> bool {
    hwnd > 0 && seen.insert(hwnd)
}

pub fn deadline_exceeded(now: Instant, deadline: Instant) -> bool {
    now > deadline
}

pub fn cap_items<T>(mut items: Vec<T>, max_items: usize) -> Vec<T> {
    items.truncate(max_items);
    items
}

/// Merge interactive and static UIA items preserving visit order so static text
/// is capped at `max_static` and never crowds out interactive controls.
pub fn merge_bounded_ui_items(
    mut interactive: Vec<(usize, UiSnapshotItem)>,
    mut static_items: Vec<(usize, UiSnapshotItem)>,
    max_items: usize,
    max_static: usize,
) -> Vec<UiSnapshotItem> {
    interactive.truncate(max_items);
    let remaining = max_items.saturating_sub(interactive.len());
    static_items.truncate(max_static.min(remaining));
    interactive.extend(static_items);
    interactive.sort_by_key(|(idx, _)| *idx);
    interactive.into_iter().map(|(_, item)| item).collect()
}

// ------------------------------------------------------------- Windows impl ---

#[cfg(windows)]
mod platform {
    use super::*;
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{mpsc, Mutex, OnceLock};
    use std::time::{Duration, Instant};
    use windows_sys::core::GUID;
    use windows_sys::Win32::Foundation::{CloseHandle, SysFreeString, HWND, RECT};
    use windows_sys::Win32::Graphics::Dwm::{
        DwmGetWindowAttribute, DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS,
    };
    use windows_sys::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER,
        COINIT_APARTMENTTHREADED,
    };
    use windows_sys::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryA};
    use windows_sys::Win32::System::Threading::{
        GetCurrentProcessId, OpenProcess, QueryFullProcessImageNameW,
        PROCESS_QUERY_LIMITED_INFORMATION,
    };
    use windows_sys::Win32::System::Variant::{VariantClear, VARIANT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetClassNameW, GetTopWindow, GetWindow, GetWindowRect, GetWindowTextLengthW,
        GetWindowTextW, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
        SendMessageTimeoutW, GW_HWNDNEXT, SMTO_ABORTIFHUNG,
    };

    type Hr = i32;
    type ComPtr = *mut c_void;

    const CLSID_CUIAUTOMATION: GUID = GUID::from_u128(0xFF48DBA4_60EF_4201_AA87_54103EEF594E);
    const IID_IUI_AUTOMATION: GUID = GUID::from_u128(0x30CBE57D_D9D0_452A_AB13_7AC5AC4825EE);
    // Verified against Windows SDK 10.0.26100.0 um/UIAutomationClient.h.
    const IID_IUI_AUTOMATION2: GUID = GUID::from_u128(0x34723AFF_0C9D_49D0_9896_7AB52DF8CD8A);

    // Verified against Windows SDK 10.0.26100.0 um/UIAutomationClient.h (0..2 = IUnknown).
    const VT_QUERY_INTERFACE: usize = 0;
    const VT_RELEASE: usize = 2;
    const VT_UIA_ELEMENT_FROM_HANDLE: usize = 6;
    const VT_UIA_CREATE_CACHE_REQUEST: usize = 20;
    const VT_UIA_CREATE_TRUE_CONDITION: usize = 21;
    const VT_UIA_CREATE_PROPERTY_CONDITION: usize = 23;
    const VT_UIA_CREATE_OR_CONDITION_FROM_NATIVE_ARRAY: usize = 30;
    const VT_EL_FIND_ALL_BUILD_CACHE: usize = 8;
    const VT_EL_GET_CACHED_PROPERTY_VALUE: usize = 12;
    const VT_EL_CACHED_CONTROL_TYPE: usize = 53;
    const VT_EL_CACHED_NAME: usize = 55;
    const VT_EL_CACHED_HAS_KEYBOARD_FOCUS: usize = 58;
    const VT_EL_CACHED_IS_ENABLED: usize = 60;
    const VT_EL_CACHED_IS_PASSWORD: usize = 67;
    const VT_EL_CACHED_IS_OFFSCREEN: usize = 70;
    const VT_EL_CACHED_BOUNDING_RECT: usize = 75;
    const VT_ARR_GET_LENGTH: usize = 3;
    const VT_ARR_GET_ELEMENT: usize = 4;
    const VT_CACHE_ADD_PROPERTY: usize = 3;
    const VT_CACHE_PUT_ELEMENT_MODE: usize = 11;
    const VT_UIA2_PUT_TRANSACTION_TIMEOUT: usize = 63;

    const UIA_BOUNDING_RECTANGLE_PROPERTY_ID: i32 = 30001;
    const UIA_CONTROL_TYPE_PROPERTY_ID: i32 = 30003;
    const UIA_NAME_PROPERTY_ID: i32 = 30005;
    const UIA_HAS_KEYBOARD_FOCUS_PROPERTY_ID: i32 = 30008;
    const UIA_IS_ENABLED_PROPERTY_ID: i32 = 30010;
    const UIA_IS_PASSWORD_PROPERTY_ID: i32 = 30019;
    const UIA_IS_OFFSCREEN_PROPERTY_ID: i32 = 30022;
    const UIA_VALUE_VALUE_PROPERTY_ID: i32 = 30045;
    const UIA_SELECTION_ITEM_IS_SELECTED_PROPERTY_ID: i32 = 30079;
    const UIA_TOGGLE_TOGGLE_STATE_PROPERTY_ID: i32 = 30086;

    const TREE_SCOPE_DESCENDANTS: i32 = 4;
    const AUTOMATION_ELEMENT_MODE_NONE: i32 = 0;
    const OBJID_CLIENT: isize = -4;
    const UIA_TRANSACTION_TIMEOUT_MS: u32 = 1200;

    const VT_I4: u16 = 3;
    const VT_BSTR: u16 = 8;
    const VT_BOOL: u16 = 11;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct RawVariant {
        vt: u16,
        w_reserved1: u16,
        w_reserved2: u16,
        w_reserved3: u16,
        data: [u64; 2],
    }

    const _: () = assert!(size_of::<RawVariant>() == size_of::<VARIANT>());

    impl RawVariant {
        fn empty() -> Self {
            Self {
                vt: 0,
                w_reserved1: 0,
                w_reserved2: 0,
                w_reserved3: 0,
                data: [0; 2],
            }
        }

        fn from_i32(val: i32) -> Self {
            Self {
                vt: VT_I4,
                w_reserved1: 0,
                w_reserved2: 0,
                w_reserved3: 0,
                data: [val as u32 as u64, 0],
            }
        }

        fn as_i32(&self) -> Option<i32> {
            if self.vt == VT_I4 {
                Some(self.data[0] as u32 as i32)
            } else {
                None
            }
        }

        fn as_bool(&self) -> Option<bool> {
            if self.vt == VT_BOOL {
                Some((self.data[0] as u16 as i16) != 0)
            } else {
                None
            }
        }

        unsafe fn as_bstr_string(&self) -> Option<String> {
            if self.vt != VT_BSTR {
                return None;
            }
            let raw = self.data[0] as usize as *const u16;
            if raw.is_null() {
                return Some(String::new());
            }
            let len_bytes = *((raw as *const u8).sub(4) as *const u32) as usize;
            Some(String::from_utf16_lossy(std::slice::from_raw_parts(
                raw,
                len_bytes / 2,
            )))
        }
    }

    struct VariantGuard(RawVariant);

    impl VariantGuard {
        fn empty() -> Self {
            Self(RawVariant::empty())
        }
    }

    impl Drop for VariantGuard {
        fn drop(&mut self) {
            if self.0.vt != 0 {
                unsafe {
                    let _ = VariantClear(&mut self.0 as *mut RawVariant as *mut VARIANT);
                }
            }
        }
    }

    // ------------------------------------------------------------- COM helpers ---

    unsafe fn vtable(obj: ComPtr) -> *const *const c_void {
        *(obj as *const *const *const c_void)
    }

    unsafe fn call<F: Copy>(obj: ComPtr, slot: usize) -> F {
        std::mem::transmute_copy(&*vtable(obj).add(slot))
    }

    unsafe fn release(obj: ComPtr) {
        if obj.is_null() {
            return;
        }
        let f: unsafe extern "system" fn(ComPtr) -> u32 = call(obj, VT_RELEASE);
        f(obj);
    }

    struct ComGuard(pub ComPtr);

    impl Drop for ComGuard {
        fn drop(&mut self) {
            unsafe { release(self.0) }
        }
    }

    /// Only calls `CoUninitialize` when this call actually initialized COM.
    struct ComInit(bool);

    impl ComInit {
        fn new() -> Self {
            let hr = unsafe {
                CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32)
            };
            // S_OK / S_FALSE balanced; RPC_E_CHANGED_MODE leaves COM alone.
            Self(hr == 0 || hr == 1)
        }
    }

    impl Drop for ComInit {
        fn drop(&mut self) {
            if self.0 {
                unsafe { CoUninitialize() }
            }
        }
    }

    unsafe fn take_bstr(raw: *const u16) -> String {
        if raw.is_null() {
            return String::new();
        }
        let len_bytes = *((raw as *const u8).sub(4) as *const u32) as usize;
        let text = String::from_utf16_lossy(std::slice::from_raw_parts(raw, len_bytes / 2));
        SysFreeString(raw);
        text
    }

    unsafe fn cached_bool(el: ComPtr, slot: usize) -> Option<bool> {
        let mut v: i32 = 0;
        let f: unsafe extern "system" fn(ComPtr, *mut i32) -> Hr = call(el, slot);
        if f(el, &mut v) == 0 {
            Some(v != 0)
        } else {
            None
        }
    }

    unsafe fn cached_control_type(el: ComPtr) -> i32 {
        let mut v: i32 = 0;
        let f: unsafe extern "system" fn(ComPtr, *mut i32) -> Hr =
            call(el, VT_EL_CACHED_CONTROL_TYPE);
        if f(el, &mut v) == 0 {
            v
        } else {
            0
        }
    }

    unsafe fn cached_name(el: ComPtr) -> String {
        let mut raw: *const u16 = std::ptr::null();
        let f: unsafe extern "system" fn(ComPtr, *mut *const u16) -> Hr =
            call(el, VT_EL_CACHED_NAME);
        if f(el, &mut raw) != 0 || raw.is_null() {
            return String::new();
        }
        take_bstr(raw)
    }

    unsafe fn cached_rect(el: ComPtr) -> Option<(i32, i32, i32, i32)> {
        let mut rc: RECT = std::mem::zeroed();
        let f: unsafe extern "system" fn(ComPtr, *mut RECT) -> Hr =
            call(el, VT_EL_CACHED_BOUNDING_RECT);
        if f(el, &mut rc) == 0 {
            Some((rc.left, rc.top, rc.right, rc.bottom))
        } else {
            None
        }
    }

    unsafe fn cached_property_variant(el: ComPtr, property_id: i32) -> Option<VariantGuard> {
        let mut var = VariantGuard::empty();
        let f: unsafe extern "system" fn(ComPtr, i32, *mut RawVariant) -> Hr =
            call(el, VT_EL_GET_CACHED_PROPERTY_VALUE);
        if f(el, property_id, &mut var.0) == 0 {
            Some(var)
        } else {
            None
        }
    }

    unsafe fn cached_checked_state(el: ComPtr) -> Option<bool> {
        if let Some(var) = cached_property_variant(el, UIA_TOGGLE_TOGGLE_STATE_PROPERTY_ID) {
            if let Some(state) = var.0.as_i32() {
                // ToggleState_Off = 0, ToggleState_On = 1, Indeterminate = 2
                if state == 1 {
                    return Some(true);
                }
                if state == 0 {
                    return Some(false);
                }
            }
        }
        if let Some(var) = cached_property_variant(el, UIA_SELECTION_ITEM_IS_SELECTED_PROPERTY_ID) {
            if let Some(selected) = var.0.as_bool() {
                if selected {
                    return Some(true);
                }
            }
        }
        None
    }

    unsafe fn cached_value_string(el: ComPtr) -> String {
        if let Some(var) = cached_property_variant(el, UIA_VALUE_VALUE_PROPERTY_ID) {
            if let Some(val) = var.0.as_bstr_string() {
                return val;
            }
        }
        String::new()
    }

    unsafe fn build_control_type_or_condition(
        uia: ComPtr,
        control_types: &[i32],
    ) -> Result<ComGuard, String> {
        let create_prop: unsafe extern "system" fn(ComPtr, i32, RawVariant, *mut ComPtr) -> Hr =
            call(uia, VT_UIA_CREATE_PROPERTY_CONDITION);
        let mut guards: Vec<ComGuard> = Vec::with_capacity(control_types.len());
        let mut raw_ptrs: Vec<ComPtr> = Vec::with_capacity(control_types.len());
        for &ct in control_types {
            let mut cond_raw: ComPtr = std::ptr::null_mut();
            let hr = create_prop(
                uia,
                UIA_CONTROL_TYPE_PROPERTY_ID,
                RawVariant::from_i32(ct),
                &mut cond_raw,
            );
            if hr == 0 && !cond_raw.is_null() {
                raw_ptrs.push(cond_raw);
                guards.push(ComGuard(cond_raw));
            }
        }
        if !raw_ptrs.is_empty() {
            let mut or_raw: ComPtr = std::ptr::null_mut();
            let create_or: unsafe extern "system" fn(
                ComPtr,
                *const ComPtr,
                i32,
                *mut ComPtr,
            ) -> Hr = call(uia, VT_UIA_CREATE_OR_CONDITION_FROM_NATIVE_ARRAY);
            let hr = create_or(uia, raw_ptrs.as_ptr(), raw_ptrs.len() as i32, &mut or_raw);
            if hr == 0 && !or_raw.is_null() {
                return Ok(ComGuard(or_raw));
            }
        }
        // Safe fallback to TrueCondition only if OrCondition construction fails unexpectedly.
        let mut cond_raw: ComPtr = std::ptr::null_mut();
        let create_true: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
            call(uia, VT_UIA_CREATE_TRUE_CONDITION);
        let hr = create_true(uia, &mut cond_raw);
        if hr != 0 || cond_raw.is_null() {
            return Err(format!("condition_failed: 0x{:08X}", hr as u32));
        }
        Ok(ComGuard(cond_raw))
    }

    // --------------------------------------------------------- window listing ---

    pub fn list_windows_zorder(max_windows: usize) -> Vec<WindowSnapshot> {
        let mut out: Vec<WindowSnapshot> = Vec::new();
        if max_windows == 0 {
            return out;
        }
        let mut seen: HashSet<isize> = HashSet::new();
        unsafe {
            let mut hwnd = GetTopWindow(std::ptr::null_mut());
            while !hwnd.is_null() {
                let raw = hwnd as isize;
                if !accept_hwnd(&mut seen, raw) {
                    break;
                }
                if let Some(snap) = snapshot_window(hwnd, raw, out.len()) {
                    out.push(snap);
                    if out.len() >= max_windows {
                        break;
                    }
                }
                hwnd = GetWindow(hwnd, GW_HWNDNEXT);
            }
        }
        out
    }

    unsafe fn snapshot_window(hwnd: HWND, raw: isize, z_index: usize) -> Option<WindowSnapshot> {
        let visible = IsWindowVisible(hwnd) != 0;
        let minimized = IsIconic(hwnd) != 0;
        let cloaked = is_window_cloaked(hwnd);
        if !visible || minimized || cloaked {
            return None;
        }
        let mut class_buf = [0u16; 128];
        let class_len = GetClassNameW(hwnd, class_buf.as_mut_ptr(), class_buf.len() as i32);
        let class_name = if class_len > 0 {
            String::from_utf16_lossy(&class_buf[..(class_len as usize).min(class_buf.len())])
        } else {
            String::new()
        };
        let mut rc: RECT = std::mem::zeroed();
        let dwm_ok = DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS as u32,
            &mut rc as *mut RECT as *mut c_void,
            size_of::<RECT>() as u32,
        ) == 0;
        if !dwm_ok && GetWindowRect(hwnd, &mut rc) == 0 {
            return None;
        }
        let rect = (rc.left, rc.top, rc.right, rc.bottom);
        if !window_is_eligible(raw, visible, minimized, cloaked, &class_name, rect) {
            return None;
        }
        let title = window_title(hwnd);
        let mut pid: u32 = 0;
        GetWindowThreadProcessId(hwnd, &mut pid);
        if pid == 0 || pid == GetCurrentProcessId() {
            return None;
        }
        let process_name = process_name_for_pid(pid);
        Some(WindowSnapshot {
            hwnd: raw,
            title,
            process_name,
            rect,
            z_index,
            is_minimized: minimized,
            is_cloaked: cloaked,
        })
    }

    unsafe fn window_title(hwnd: HWND) -> String {
        let len = GetWindowTextLengthW(hwnd);
        if len <= 0 {
            return String::new();
        }
        let cap = (len as usize + 1).min(4096);
        let mut buf = vec![0u16; cap];
        let n = GetWindowTextW(hwnd, buf.as_mut_ptr(), cap as i32);
        if n <= 0 {
            return String::new();
        }
        String::from_utf16_lossy(&buf[..(n as usize).min(cap)])
    }

    unsafe fn is_window_cloaked(hwnd: HWND) -> bool {
        let mut cloaked: u32 = 0;
        let hr = DwmGetWindowAttribute(
            hwnd,
            DWMWA_CLOAKED as u32,
            &mut cloaked as *mut u32 as *mut c_void,
            size_of::<u32>() as u32,
        );
        hr == 0 && cloaked != 0
    }

    unsafe fn process_name_for_pid(pid: u32) -> String {
        if pid == 0 {
            return String::new();
        }
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return String::new();
        }
        let mut buf = [0u16; 1024];
        let mut size = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(handle, 0, buf.as_mut_ptr(), &mut size);
        CloseHandle(handle);
        if ok == 0 || size == 0 {
            return String::new();
        }
        basename(&String::from_utf16_lossy(
            &buf[..(size as usize).min(buf.len())],
        ))
    }

    // ------------------------------------------------------- accessibility ---

    pub fn nudge_accessibility(hwnd: isize, timeout_ms: u32) -> bool {
        if hwnd <= 0 {
            return false;
        }
        let mut result: usize = 0;
        let ok = unsafe {
            SendMessageTimeoutW(
                hwnd as HWND,
                0x003D, // WM_GETOBJECT
                0,
                OBJID_CLIENT,
                SMTO_ABORTIFHUNG,
                timeout_ms.max(10),
                &mut result as *mut usize,
            )
        };
        ok != 0
    }

    // ------------------------------------------------ persistent UIA worker ---

    struct UiaJob {
        hwnd: isize,
        max_visited: usize,
        max_items: usize,
        timeout_ms: f64,
        include_static_text: bool,
        reply: mpsc::SyncSender<Result<Vec<UiSnapshotItem>, String>>,
    }

    struct UiaWorkerHandle {
        generation: u64,
        tx: mpsc::Sender<UiaJob>,
    }

    struct UiaStaState {
        _com: ComInit,
        uia: ComGuard,
        cache: ComGuard,
        cond_interactive: ComGuard,
        cond_with_text: ComGuard,
    }

    impl UiaStaState {
        fn init() -> Result<Self, String> {
            let com = ComInit::new();
            let mut uia_raw: ComPtr = std::ptr::null_mut();
            let hr = unsafe {
                CoCreateInstance(
                    &CLSID_CUIAUTOMATION,
                    std::ptr::null_mut(),
                    CLSCTX_INPROC_SERVER,
                    &IID_IUI_AUTOMATION,
                    &mut uia_raw,
                )
            };
            if hr != 0 || uia_raw.is_null() {
                return Err(format!("uia_init_failed: 0x{:08X}", hr as u32));
            }
            let uia = ComGuard(uia_raw);

            // Best-effort per-client transaction timeout (1200 ms); ignore if IUIAutomation2 is absent.
            unsafe {
                let mut uia2_raw: ComPtr = std::ptr::null_mut();
                let query_interface: unsafe extern "system" fn(
                    ComPtr,
                    *const GUID,
                    *mut ComPtr,
                ) -> Hr = call(uia.0, VT_QUERY_INTERFACE);
                if query_interface(uia.0, &IID_IUI_AUTOMATION2, &mut uia2_raw) == 0
                    && !uia2_raw.is_null()
                {
                    let uia2 = ComGuard(uia2_raw);
                    let put_transaction_timeout: unsafe extern "system" fn(ComPtr, u32) -> Hr =
                        call(uia2.0, VT_UIA2_PUT_TRANSACTION_TIMEOUT);
                    let _ = put_transaction_timeout(uia2.0, UIA_TRANSACTION_TIMEOUT_MS);
                }
            }

            let cache = unsafe {
                let mut cache_raw: ComPtr = std::ptr::null_mut();
                let create_cache: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                    call(uia.0, VT_UIA_CREATE_CACHE_REQUEST);
                let hr = create_cache(uia.0, &mut cache_raw);
                if hr != 0 || cache_raw.is_null() {
                    return Err(format!("cache_request_failed: 0x{:08X}", hr as u32));
                }
                let cache = ComGuard(cache_raw);
                let add_property: unsafe extern "system" fn(ComPtr, i32) -> Hr =
                    call(cache.0, VT_CACHE_ADD_PROPERTY);
                for prop in [
                    UIA_BOUNDING_RECTANGLE_PROPERTY_ID,
                    UIA_CONTROL_TYPE_PROPERTY_ID,
                    UIA_NAME_PROPERTY_ID,
                    UIA_HAS_KEYBOARD_FOCUS_PROPERTY_ID,
                    UIA_IS_ENABLED_PROPERTY_ID,
                    UIA_IS_PASSWORD_PROPERTY_ID,
                    UIA_IS_OFFSCREEN_PROPERTY_ID,
                    UIA_VALUE_VALUE_PROPERTY_ID,
                    UIA_SELECTION_ITEM_IS_SELECTED_PROPERTY_ID,
                    UIA_TOGGLE_TOGGLE_STATE_PROPERTY_ID,
                ] {
                    let hr = add_property(cache.0, prop);
                    if hr != 0 {
                        return Err(format!("cache_add_property_failed: 0x{:08X}", hr as u32));
                    }
                }
                let put_mode: unsafe extern "system" fn(ComPtr, i32) -> Hr =
                    call(cache.0, VT_CACHE_PUT_ELEMENT_MODE);
                put_mode(cache.0, AUTOMATION_ELEMENT_MODE_NONE);
                cache
            };

            let cond_interactive =
                unsafe { build_control_type_or_condition(uia.0, &snapshot_control_types(false))? };
            let cond_with_text =
                unsafe { build_control_type_or_condition(uia.0, &snapshot_control_types(true))? };

            Ok(Self {
                _com: com,
                uia,
                cache,
                cond_interactive,
                cond_with_text,
            })
        }

        fn run_snapshot(&self, job: &UiaJob) -> Result<Vec<UiSnapshotItem>, String> {
            let ms = if job.timeout_ms.is_finite() {
                job.timeout_ms.min(60_000.0)
            } else {
                60_000.0
            };
            let deadline = Instant::now() + Duration::from_secs_f64(ms / 1000.0);
            if deadline_exceeded(Instant::now(), deadline) {
                return Ok(Vec::new());
            }

            let cond = if job.include_static_text {
                self.cond_with_text.0
            } else {
                self.cond_interactive.0
            };

            unsafe {
                let mut root_raw: ComPtr = std::ptr::null_mut();
                let elem_from_handle: unsafe extern "system" fn(ComPtr, HWND, *mut ComPtr) -> Hr =
                    call(self.uia.0, VT_UIA_ELEMENT_FROM_HANDLE);
                let hr = elem_from_handle(self.uia.0, job.hwnd as HWND, &mut root_raw);
                if hr != 0 || root_raw.is_null() {
                    return Err(format!("element_from_handle_failed: 0x{:08X}", hr as u32));
                }
                let root = ComGuard(root_raw);

                let mut arr_raw: ComPtr = std::ptr::null_mut();
                let find_all: unsafe extern "system" fn(
                    ComPtr,
                    i32,
                    ComPtr,
                    ComPtr,
                    *mut ComPtr,
                ) -> Hr = call(root.0, VT_EL_FIND_ALL_BUILD_CACHE);
                let hr = find_all(
                    root.0,
                    TREE_SCOPE_DESCENDANTS,
                    cond,
                    self.cache.0,
                    &mut arr_raw,
                );
                if hr != 0 || arr_raw.is_null() {
                    return Err(format!("find_all_failed: 0x{:08X}", hr as u32));
                }
                let arr = ComGuard(arr_raw);

                let mut total: i32 = 0;
                let get_len: unsafe extern "system" fn(ComPtr, *mut i32) -> Hr =
                    call(arr.0, VT_ARR_GET_LENGTH);
                let hr = get_len(arr.0, &mut total);
                if hr != 0 {
                    return Err(format!("element_array_length_failed: 0x{:08X}", hr as u32));
                }
                if total <= 0 {
                    return Ok(Vec::new());
                }

                let limit = (total as usize).min(job.max_visited);
                let get_el: unsafe extern "system" fn(ComPtr, i32, *mut ComPtr) -> Hr =
                    call(arr.0, VT_ARR_GET_ELEMENT);
                let mut interactive_items: Vec<(usize, UiSnapshotItem)> = Vec::new();
                let mut static_items: Vec<(usize, UiSnapshotItem)> = Vec::new();
                for idx in 0..limit {
                    if deadline_exceeded(Instant::now(), deadline) {
                        break;
                    }
                    let mut el_raw: ComPtr = std::ptr::null_mut();
                    if get_el(arr.0, idx as i32, &mut el_raw) != 0 || el_raw.is_null() {
                        continue;
                    }
                    let el = ComGuard(el_raw);

                    // Fail closed: if IsPassword cannot be confirmed false, skip immediately.
                    if cached_bool(el.0, VT_EL_CACHED_IS_PASSWORD) != Some(false) {
                        continue;
                    }
                    if cached_bool(el.0, VT_EL_CACHED_IS_OFFSCREEN) == Some(true) {
                        continue;
                    }
                    let control_type = cached_control_type(el.0);
                    let is_static = control_type == UIA_TEXT_CONTROL_TYPE;
                    if is_static && static_items.len() >= MAX_STATIC_TEXT_ITEMS {
                        continue;
                    }
                    if !is_interactive_role(control_type)
                        && !(job.include_static_text && is_static)
                    {
                        continue;
                    }
                    let Some((left, top, right, bottom)) = cached_rect(el.0) else {
                        continue;
                    };
                    let raw_name = cached_name(el.0);
                    let Some((role, name, is_static)) = accept_ui_control(
                        control_type,
                        &raw_name,
                        left,
                        top,
                        right,
                        bottom,
                        false,
                        false,
                        job.include_static_text,
                    ) else {
                        continue;
                    };
                    let focused =
                        cached_bool(el.0, VT_EL_CACHED_HAS_KEYBOARD_FOCUS).unwrap_or(false);
                    let is_enabled = cached_bool(el.0, VT_EL_CACHED_IS_ENABLED).unwrap_or(true);
                    let checked = cached_checked_state(el.0);
                    let value = if is_editable_control_type(control_type) {
                        let raw_val = cached_value_string(el.0);
                        redact_and_truncate_value(&raw_val, &name, false, MAX_VALUE_LEN)
                    } else {
                        String::new()
                    };
                    let snap = UiSnapshotItem {
                        role: role.to_string(),
                        name,
                        left,
                        top,
                        right,
                        bottom,
                        is_static,
                        focused,
                        is_enabled,
                        checked,
                        value,
                        source: "rust_uia".to_string(),
                    };
                    if is_static {
                        static_items.push((idx, snap));
                    } else {
                        interactive_items.push((idx, snap));
                        if interactive_items.len() >= job.max_items {
                            break;
                        }
                    }
                }
                Ok(merge_bounded_ui_items(
                    interactive_items,
                    static_items,
                    job.max_items,
                    MAX_STATIC_TEXT_ITEMS,
                ))
            }
        }
    }

    static UIA_WORKER: OnceLock<Mutex<Option<UiaWorkerHandle>>> = OnceLock::new();
    static UIA_WORKER_GEN: AtomicU64 = AtomicU64::new(1);

    fn spawn_uia_worker() -> UiaWorkerHandle {
        let generation = UIA_WORKER_GEN.fetch_add(1, Ordering::Relaxed);
        let (tx, rx) = mpsc::channel::<UiaJob>();
        let _ = std::thread::Builder::new()
            .name(format!("ima-uia-sta-{generation}"))
            .spawn(move || {
                let state = match UiaStaState::init() {
                    Ok(s) => s,
                    Err(err) => {
                        if let Ok(job) = rx.recv() {
                            let _ = job.reply.send(Err(err));
                        }
                        return;
                    }
                };
                while let Ok(job) = rx.recv() {
                    let res = state.run_snapshot(&job);
                    let _ = job.reply.send(res);
                }
            });
        UiaWorkerHandle { generation, tx }
    }

    fn get_or_spawn_worker() -> (u64, mpsc::Sender<UiaJob>) {
        let lock = UIA_WORKER.get_or_init(|| Mutex::new(None));
        let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
        if guard.is_none() {
            *guard = Some(spawn_uia_worker());
        }
        let handle = guard.as_ref().unwrap();
        (handle.generation, handle.tx.clone())
    }

    fn invalidate_worker(generation: u64) {
        if let Some(lock) = UIA_WORKER.get() {
            let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(h) = guard.as_ref() {
                if h.generation == generation {
                    *guard = None;
                }
            }
        }
    }

    pub fn extract_ui_snapshot(
        hwnd: isize,
        max_visited: usize,
        max_items: usize,
        timeout_ms: f64,
        include_static_text: bool,
    ) -> Result<Vec<UiSnapshotItem>, String> {
        if hwnd <= 0 {
            return Err("invalid hwnd".to_string());
        }
        if max_visited == 0 || max_items == 0 {
            return Ok(Vec::new());
        }
        if !(timeout_ms > 0.0) {
            return Ok(Vec::new());
        }
        let ms = if timeout_ms.is_finite() {
            timeout_ms.min(60_000.0)
        } else {
            60_000.0
        };
        let wait_budget = Duration::from_secs_f64((ms + (UIA_TRANSACTION_TIMEOUT_MS as f64) + 250.0) / 1000.0);

        for attempt in 0..2 {
            let (gen, tx) = get_or_spawn_worker();
            let (reply_tx, reply_rx) = mpsc::sync_channel(1);
            let job = UiaJob {
                hwnd,
                max_visited,
                max_items,
                timeout_ms: ms,
                include_static_text,
                reply: reply_tx,
            };
            if tx.send(job).is_err() {
                invalidate_worker(gen);
                if attempt == 0 {
                    continue;
                }
                return Err("uia_worker_disconnected".to_string());
            }
            match reply_rx.recv_timeout(wait_budget) {
                Ok(Ok(items)) => return Ok(items),
                Ok(Err(err)) => {
                    if err.starts_with("uia_init_failed") {
                        invalidate_worker(gen);
                    }
                    return Err(err);
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    invalidate_worker(gen);
                    return Err("uia_worker_timeout".to_string());
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    invalidate_worker(gen);
                    if attempt == 0 {
                        continue;
                    }
                    return Err("uia_worker_disconnected".to_string());
                }
            }
        }
        Err("uia_worker_unavailable".to_string())
    }

    // --------------------------------------------------- WinRT local OCR ---

    type HString = *mut c_void;

    #[repr(C, align(8))]
    struct HstringHeader {
        _reserved: [u8; 24],
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct WinRtRect {
        x: f32,
        y: f32,
        width: f32,
        height: f32,
    }

    struct CombaseApi {
        ro_initialize: unsafe extern "system" fn(i32) -> Hr,
        ro_uninitialize: unsafe extern "system" fn(),
        ro_get_activation_factory: unsafe extern "system" fn(HString, *const GUID, *mut ComPtr) -> Hr,
        create_string_ref:
            unsafe extern "system" fn(*const u16, u32, *mut HstringHeader, *mut HString) -> Hr,
        get_string_raw_buf: unsafe extern "system" fn(HString, *mut u32) -> *const u16,
        delete_string: unsafe extern "system" fn(HString) -> Hr,
    }

    // Verified against Windows SDK 10.0.26100.0 winrt/*.h
    const IID_IOCR_ENGINE_STATICS: GUID = GUID::from_u128(0x5BFFA85A_3384_3540_9940_699120D428A8);
    const IID_ISOFTWARE_BITMAP_STATICS: GUID =
        GUID::from_u128(0xDF0385DB_672F_4A9D_806E_C2442F343E86);
    const IID_IBUFFER_FACTORY: GUID = GUID::from_u128(0x71AF914D_C10F_484B_BC50_14BC623B3A27);
    const IID_IBUFFER_BYTE_ACCESS: GUID = GUID::from_u128(0x905A0FEF_BC53_11DF_8C49_001E4FC686DA);
    const IID_IASYNC_INFO: GUID = GUID::from_u128(0x00000036_0000_0000_C000_000000000046);
    const IID_ICLOSABLE: GUID = GUID::from_u128(0x30D5A829_7FA4_4026_83BB_D75BAE4EA99E);

    const RO_INIT_MULTITHREADED: i32 = 1;
    const RPC_E_CHANGED_MODE: Hr = -2147417850; // 0x80010106
    const BITMAP_PIXEL_FORMAT_BGRA8: i32 = 87;
    const BITMAP_ALPHA_PREMULTIPLIED: i32 = 0;

    static COMBASE_API: OnceLock<Option<CombaseApi>> = OnceLock::new();

    fn combase_api() -> Option<&'static CombaseApi> {
        COMBASE_API
            .get_or_init(|| unsafe {
                let module = LoadLibraryA(b"combase.dll\0".as_ptr());
                if module.is_null() {
                    return None;
                }
                let p_init = GetProcAddress(module, b"RoInitialize\0".as_ptr())?;
                let p_uninit = GetProcAddress(module, b"RoUninitialize\0".as_ptr())?;
                let p_factory = GetProcAddress(module, b"RoGetActivationFactory\0".as_ptr())?;
                let p_ref = GetProcAddress(module, b"WindowsCreateStringReference\0".as_ptr())?;
                let p_raw = GetProcAddress(module, b"WindowsGetStringRawBuffer\0".as_ptr())?;
                let p_del = GetProcAddress(module, b"WindowsDeleteString\0".as_ptr())?;
                Some(CombaseApi {
                    ro_initialize: std::mem::transmute(p_init),
                    ro_uninitialize: std::mem::transmute(p_uninit),
                    ro_get_activation_factory: std::mem::transmute(p_factory),
                    create_string_ref: std::mem::transmute(p_ref),
                    get_string_raw_buf: std::mem::transmute(p_raw),
                    delete_string: std::mem::transmute(p_del),
                })
            })
            .as_ref()
    }

    unsafe fn ro_activation_factory(
        api: &CombaseApi,
        class_name: &str,
        iid: &GUID,
    ) -> Option<ComGuard> {
        let wide: Vec<u16> = class_name.encode_utf16().chain(std::iter::once(0)).collect();
        let len = (wide.len() - 1) as u32;
        let mut header = HstringHeader { _reserved: [0; 24] };
        let mut hstr: HString = std::ptr::null_mut();
        if (api.create_string_ref)(wide.as_ptr(), len, &mut header, &mut hstr) != 0 {
            return None;
        }
        let mut factory: ComPtr = std::ptr::null_mut();
        let hr = (api.ro_get_activation_factory)(hstr, iid, &mut factory);
        if hr != 0 || factory.is_null() {
            return None;
        }
        Some(ComGuard(factory))
    }

    unsafe fn take_hstring(api: &CombaseApi, hstr: HString) -> String {
        if hstr.is_null() {
            return String::new();
        }
        let mut len: u32 = 0;
        let ptr = (api.get_string_raw_buf)(hstr, &mut len);
        let text = if !ptr.is_null() && len > 0 {
            String::from_utf16_lossy(std::slice::from_raw_parts(ptr, len as usize))
        } else {
            String::new()
        };
        let _ = (api.delete_string)(hstr);
        text
    }

    unsafe fn close_if_closable(obj: ComPtr) {
        let mut closable_raw: ComPtr = std::ptr::null_mut();
        let qi: unsafe extern "system" fn(ComPtr, *const GUID, *mut ComPtr) -> Hr =
            call(obj, VT_QUERY_INTERFACE);
        if qi(obj, &IID_ICLOSABLE, &mut closable_raw) == 0 && !closable_raw.is_null() {
            let closable = ComGuard(closable_raw);
            let close_fn: unsafe extern "system" fn(ComPtr) -> Hr = call(closable.0, 6);
            let _ = close_fn(closable.0);
        }
    }

    fn run_ocr_on_current_mta(api: &CombaseApi, bgra: &[u8], width: u32, height: u32) -> Vec<OcrSpan> {
        unsafe {
            let Some(ocr_statics) = ro_activation_factory(
                api,
                "Windows.Media.Ocr.OcrEngine",
                &IID_IOCR_ENGINE_STATICS,
            ) else {
                return Vec::new();
            };

            let mut max_dim: u32 = 0;
            let get_max_dim: unsafe extern "system" fn(ComPtr, *mut u32) -> Hr =
                call(ocr_statics.0, 6);
            if get_max_dim(ocr_statics.0, &mut max_dim) == 0
                && max_dim > 0
                && (width > max_dim || height > max_dim)
            {
                return Vec::new();
            }

            let mut engine_raw: ComPtr = std::ptr::null_mut();
            let try_create: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                call(ocr_statics.0, 10);
            if try_create(ocr_statics.0, &mut engine_raw) != 0 || engine_raw.is_null() {
                return Vec::new();
            }
            let engine = ComGuard(engine_raw);

            // Allocate Windows.Storage.Streams.Buffer and copy BGRA bytes via IBufferByteAccess.
            let Some(buf_factory) = ro_activation_factory(
                api,
                "Windows.Storage.Streams.Buffer",
                &IID_IBUFFER_FACTORY,
            ) else {
                return Vec::new();
            };
            let byte_len = match u32::try_from(bgra.len()) {
                Ok(n) => n,
                Err(_) => return Vec::new(),
            };
            let mut ibuf_raw: ComPtr = std::ptr::null_mut();
            let create_buf: unsafe extern "system" fn(ComPtr, u32, *mut ComPtr) -> Hr =
                call(buf_factory.0, 6);
            if create_buf(buf_factory.0, byte_len, &mut ibuf_raw) != 0 || ibuf_raw.is_null() {
                return Vec::new();
            }
            let ibuf = ComGuard(ibuf_raw);

            let put_len: unsafe extern "system" fn(ComPtr, u32) -> Hr = call(ibuf.0, 8);
            if put_len(ibuf.0, byte_len) != 0 {
                return Vec::new();
            }

            let mut byte_access_raw: ComPtr = std::ptr::null_mut();
            let qi: unsafe extern "system" fn(ComPtr, *const GUID, *mut ComPtr) -> Hr =
                call(ibuf.0, VT_QUERY_INTERFACE);
            if qi(ibuf.0, &IID_IBUFFER_BYTE_ACCESS, &mut byte_access_raw) != 0
                || byte_access_raw.is_null()
            {
                return Vec::new();
            }
            let byte_access = ComGuard(byte_access_raw);
            let mut dst_ptr: *mut u8 = std::ptr::null_mut();
            let get_buf_ptr: unsafe extern "system" fn(ComPtr, *mut *mut u8) -> Hr =
                call(byte_access.0, 3);
            if get_buf_ptr(byte_access.0, &mut dst_ptr) != 0 || dst_ptr.is_null() {
                return Vec::new();
            }
            std::ptr::copy_nonoverlapping(bgra.as_ptr(), dst_ptr, bgra.len());

            // Create SoftwareBitmap from IBuffer (Bgra8 + Premultiplied).
            let Some(bmp_statics) = ro_activation_factory(
                api,
                "Windows.Graphics.Imaging.SoftwareBitmap",
                &IID_ISOFTWARE_BITMAP_STATICS,
            ) else {
                return Vec::new();
            };
            let mut bmp_raw: ComPtr = std::ptr::null_mut();
            let create_bmp: unsafe extern "system" fn(
                ComPtr,
                ComPtr,
                i32,
                i32,
                i32,
                i32,
                *mut ComPtr,
            ) -> Hr = call(bmp_statics.0, 10);
            if create_bmp(
                bmp_statics.0,
                ibuf.0,
                BITMAP_PIXEL_FORMAT_BGRA8,
                width as i32,
                height as i32,
                BITMAP_ALPHA_PREMULTIPLIED,
                &mut bmp_raw,
            ) != 0
                || bmp_raw.is_null()
            {
                return Vec::new();
            }
            let bmp = ComGuard(bmp_raw);

            // Launch RecognizeAsync and poll IAsyncInfo until Completed (bounded 2s).
            let mut async_raw: ComPtr = std::ptr::null_mut();
            let recognize_async: unsafe extern "system" fn(ComPtr, ComPtr, *mut ComPtr) -> Hr =
                call(engine.0, 6);
            if recognize_async(engine.0, bmp.0, &mut async_raw) != 0 || async_raw.is_null() {
                close_if_closable(bmp.0);
                return Vec::new();
            }
            let async_op = ComGuard(async_raw);

            let mut info_raw: ComPtr = std::ptr::null_mut();
            let op_qi: unsafe extern "system" fn(ComPtr, *const GUID, *mut ComPtr) -> Hr =
                call(async_op.0, VT_QUERY_INTERFACE);
            if op_qi(async_op.0, &IID_IASYNC_INFO, &mut info_raw) != 0 || info_raw.is_null() {
                close_if_closable(bmp.0);
                return Vec::new();
            }
            let info = ComGuard(info_raw);
            let get_status: unsafe extern "system" fn(ComPtr, *mut i32) -> Hr = call(info.0, 7);
            let deadline = Instant::now() + Duration::from_millis(2000);
            let mut status: i32 = 0;
            loop {
                if get_status(info.0, &mut status) != 0 {
                    close_if_closable(bmp.0);
                    return Vec::new();
                }
                if status != 0 {
                    break;
                }
                if Instant::now() >= deadline {
                    let cancel_fn: unsafe extern "system" fn(ComPtr) -> Hr = call(info.0, 9);
                    let _ = cancel_fn(info.0);
                    close_if_closable(bmp.0);
                    return Vec::new();
                }
                std::thread::sleep(Duration::from_millis(1));
            }
            if status != 1 {
                let close_info: unsafe extern "system" fn(ComPtr) -> Hr = call(info.0, 10);
                let _ = close_info(info.0);
                close_if_closable(bmp.0);
                return Vec::new();
            }

            let mut result_raw: ComPtr = std::ptr::null_mut();
            let get_results: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                call(async_op.0, 8);
            let hr = get_results(async_op.0, &mut result_raw);
            let close_info: unsafe extern "system" fn(ComPtr) -> Hr = call(info.0, 10);
            let _ = close_info(info.0);
            close_if_closable(bmp.0);
            if hr != 0 || result_raw.is_null() {
                return Vec::new();
            }
            let result = ComGuard(result_raw);

            let mut lines_raw: ComPtr = std::ptr::null_mut();
            let get_lines: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                call(result.0, 6);
            if get_lines(result.0, &mut lines_raw) != 0 || lines_raw.is_null() {
                return Vec::new();
            }
            let lines = ComGuard(lines_raw);

            let mut line_count: u32 = 0;
            let lines_size: unsafe extern "system" fn(ComPtr, *mut u32) -> Hr = call(lines.0, 7);
            if lines_size(lines.0, &mut line_count) != 0 || line_count == 0 {
                return Vec::new();
            }
            let lines_get_at: unsafe extern "system" fn(ComPtr, u32, *mut ComPtr) -> Hr =
                call(lines.0, 6);

            let mut out: Vec<OcrSpan> = Vec::new();
            for li in 0..line_count.min(256) {
                let mut line_raw: ComPtr = std::ptr::null_mut();
                if lines_get_at(lines.0, li, &mut line_raw) != 0 || line_raw.is_null() {
                    continue;
                }
                let line = ComGuard(line_raw);
                let mut words_raw: ComPtr = std::ptr::null_mut();
                let get_words: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                    call(line.0, 6);
                if get_words(line.0, &mut words_raw) != 0 || words_raw.is_null() {
                    continue;
                }
                let words_vec = ComGuard(words_raw);
                let mut word_count: u32 = 0;
                let words_size: unsafe extern "system" fn(ComPtr, *mut u32) -> Hr =
                    call(words_vec.0, 7);
                if words_size(words_vec.0, &mut word_count) != 0 || word_count == 0 {
                    continue;
                }
                let words_get_at: unsafe extern "system" fn(ComPtr, u32, *mut ComPtr) -> Hr =
                    call(words_vec.0, 6);

                let mut line_words: Vec<(String, f32, f32, f32, f32)> =
                    Vec::with_capacity(word_count as usize);
                for wi in 0..word_count.min(128) {
                    let mut word_raw: ComPtr = std::ptr::null_mut();
                    if words_get_at(words_vec.0, wi, &mut word_raw) != 0 || word_raw.is_null() {
                        continue;
                    }
                    let word = ComGuard(word_raw);
                    let mut rect = WinRtRect::default();
                    let get_rect: unsafe extern "system" fn(ComPtr, *mut WinRtRect) -> Hr =
                        call(word.0, 6);
                    if get_rect(word.0, &mut rect) != 0 {
                        continue;
                    }
                    let mut htext: HString = std::ptr::null_mut();
                    let get_text: unsafe extern "system" fn(ComPtr, *mut HString) -> Hr =
                        call(word.0, 7);
                    if get_text(word.0, &mut htext) != 0 {
                        continue;
                    }
                    let text = take_hstring(api, htext);
                    if !text.is_empty() {
                        line_words.push((text, rect.x, rect.y, rect.width, rect.height));
                    }
                }
                out.extend(group_ocr_words(&line_words));
            }
            out
        }
    }

    pub fn ocr_image_bgra(bgra: &[u8], width: u32, height: u32) -> Vec<OcrSpan> {
        let Some(expected) = (width as usize)
            .checked_mul(height as usize)
            .and_then(|n| n.checked_mul(4))
        else {
            return Vec::new();
        };
        if width == 0 || height == 0 || bgra.len() != expected {
            return Vec::new();
        }
        let Some(api) = combase_api() else {
            return Vec::new();
        };

        let hr = unsafe { (api.ro_initialize)(RO_INIT_MULTITHREADED) };
        if hr == RPC_E_CHANGED_MODE {
            // Current thread is STA; run WinRT OCR cleanly on a scoped MTA helper thread.
            return std::thread::scope(|s| {
                s.spawn(|| {
                    let th_hr = unsafe { (api.ro_initialize)(RO_INIT_MULTITHREADED) };
                    let spans = run_ocr_on_current_mta(api, bgra, width, height);
                    if th_hr == 0 || th_hr == 1 {
                        unsafe { (api.ro_uninitialize)() };
                    }
                    spans
                })
                .join()
                .unwrap_or_default()
            });
        }
        let spans = run_ocr_on_current_mta(api, bgra, width, height);
        if hr == 0 || hr == 1 {
            unsafe { (api.ro_uninitialize)() };
        }
        spans
    }
}

#[cfg(windows)]
pub use platform::{extract_ui_snapshot, list_windows_zorder, nudge_accessibility, ocr_image_bgra};

#[cfg(not(windows))]
mod platform {
    use super::*;

    pub fn list_windows_zorder(_max_windows: usize) -> Vec<WindowSnapshot> {
        Vec::new()
    }

    pub fn nudge_accessibility(_hwnd: isize, _timeout_ms: u32) -> bool {
        false
    }

    pub fn extract_ui_snapshot(
        _hwnd: isize,
        _max_visited: usize,
        _max_items: usize,
        _timeout_ms: f64,
        _include_static_text: bool,
    ) -> Result<Vec<UiSnapshotItem>, String> {
        Err("unsupported_platform".to_string())
    }

    pub fn ocr_image_bgra(_bgra: &[u8], _width: u32, _height: u32) -> Vec<OcrSpan> {
        Vec::new()
    }
}

#[cfg(not(windows))]
pub use platform::{extract_ui_snapshot, list_windows_zorder, nudge_accessibility, ocr_image_bgra};

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn role_map_and_interactive_flags() {
        assert_eq!(role_name(50000), "Button");
        assert_eq!(role_name(50020), "Text");
        assert_eq!(role_name(99999), "Control");
        assert!(is_interactive_role(50004));
        assert!(is_interactive_role(50031));
        assert!(!is_interactive_role(50020));
        assert!(!is_interactive_role(50006));
        assert!(is_editable_control_type(50004));
        assert!(is_editable_control_type(50003));
        assert!(!is_editable_control_type(50000));
    }

    #[test]
    fn snapshot_control_types_include_text_only_when_requested() {
        let base = snapshot_control_types(false);
        assert_eq!(base.len(), INTERACTIVE_CONTROL_TYPES.len());
        assert!(!base.contains(&UIA_TEXT_CONTROL_TYPE));
        let with_text = snapshot_control_types(true);
        assert_eq!(with_text.len(), INTERACTIVE_CONTROL_TYPES.len() + 1);
        assert!(with_text.contains(&UIA_TEXT_CONTROL_TYPE));
    }

    #[test]
    fn redact_and_truncate_value_enforces_password_and_secret_safety() {
        // Fail closed on password controls and sensitive field names
        assert_eq!(redact_and_truncate_value("hello", "Search", true, 35), "");
        assert_eq!(
            redact_and_truncate_value("my-secret", "Enter Password", false, 35),
            ""
        );
        assert_eq!(
            redact_and_truncate_value("1234", "API Key", false, 35),
            ""
        );

        // Secret-shaped values redacted even in benignly named fields
        assert_eq!(
            redact_and_truncate_value("sk-1234567890abcdef", "Input", false, 35),
            "[REDACTED]"
        );
        assert_eq!(
            redact_and_truncate_value("4111 2222 3333 4444", "Notes", false, 35),
            "[REDACTED]"
        );
        assert_eq!(
            redact_and_truncate_value("••••••••", "Box", false, 35),
            "[REDACTED]"
        );

        // Normal values sanitized and capped <= 35 chars
        assert_eq!(
            redact_and_truncate_value("  hello\tworld  ", "Search", false, 35),
            "hello world"
        );
        let long = "a".repeat(60);
        let capped = redact_and_truncate_value(&long, "Address bar", false, 35);
        assert_eq!(capped.chars().count(), 35);
        assert!(capped.ends_with('…'));
    }

    #[test]
    fn group_ocr_words_merges_phrases_and_splits_wide_gaps() {
        let words = vec![
            ("Save".to_string(), 10.0, 20.0, 30.0, 14.0),
            ("Changes".to_string(), 46.0, 20.0, 50.0, 14.0),
            ("Cancel".to_string(), 220.0, 20.0, 45.0, 14.0),
        ];
        let spans = group_ocr_words(&words);
        assert_eq!(spans.len(), 2);
        assert_eq!(spans[0].text, "Save Changes");
        assert_eq!((spans[0].left, spans[0].top, spans[0].right, spans[0].bottom), (10, 20, 96, 34));
        assert_eq!(spans[1].text, "Cancel");
        assert_eq!((spans[1].left, spans[1].top, spans[1].right, spans[1].bottom), (220, 20, 265, 34));
    }

    #[test]
    fn ocr_image_bgra_rejects_empty_and_mismatched_buffers_cleanly() {
        assert!(ocr_image_bgra(&[], 0, 0).is_empty());
        assert!(ocr_image_bgra(&[0u8; 8], 10, 10).is_empty());
        // Valid solid blank 16x16 BGRA buffer should succeed cleanly with 0 spans.
        let blank = vec![255u8; 16 * 16 * 4];
        let spans = ocr_image_bgra(&blank, 16, 16);
        assert!(spans.is_empty());
    }

    #[test]
    fn accept_ui_control_filters_and_classifies() {
        let ok = accept_ui_control(50000, "  OK\r\n ", 10, 20, 60, 50, false, false, false);
        assert_eq!(ok, Some(("Button", "OK".to_string(), false)));

        // password, offscreen, empty name, zero-area rect all rejected
        assert_eq!(accept_ui_control(50004, "secret", 0, 0, 10, 10, true, false, true), None);
        assert_eq!(accept_ui_control(50004, "x", 0, 0, 10, 10, false, true, true), None);
        assert_eq!(accept_ui_control(50004, "   ", 0, 0, 10, 10, false, false, true), None);
        assert_eq!(accept_ui_control(50004, "x", 10, 10, 10, 20, false, false, true), None);

        // static Text gated by include_static_text; non-interactive Image always rejected
        assert_eq!(accept_ui_control(50020, "Label", 1, 2, 3, 4, false, false, false), None);
        assert_eq!(
            accept_ui_control(50020, "Label", 1, 2, 3, 4, false, false, true),
            Some(("Text", "Label".to_string(), true))
        );
        assert_eq!(accept_ui_control(50006, "Logo", 1, 2, 3, 4, false, false, true), None);
    }

    #[test]
    fn sanitize_name_collapses_and_truncates() {
        assert_eq!(sanitize_name("  Hello\t\nWorld  "), "Hello World");
        let long = "a".repeat(MAX_NAME_LEN + 20);
        let clean = sanitize_name(&long);
        assert_eq!(clean.chars().count(), MAX_NAME_LEN);
        assert!(clean.ends_with('…'));
        assert_eq!(sanitize_name(""), "");
    }

    #[test]
    fn basename_handles_both_separators() {
        assert_eq!(basename("C:\\Windows\\explorer.exe"), "explorer.exe");
        assert_eq!(basename("/usr/bin/app"), "app");
        assert_eq!(basename("plain.exe"), "plain.exe");
        assert_eq!(basename(""), "");
    }

    #[test]
    fn shell_classes_and_window_eligibility() {
        assert!(is_shell_class("Progman"));
        assert!(is_shell_class("WorkerW"));
        assert!(is_shell_class("Shell_TrayWnd"));
        assert!(is_shell_class(" shell_traywnd "));
        assert!(!is_shell_class("Notepad"));

        assert!(window_is_eligible(1, true, false, false, "Notepad", (0, 0, 100, 100)));
        assert!(!window_is_eligible(1, false, false, false, "Notepad", (0, 0, 100, 100)));
        assert!(!window_is_eligible(1, true, true, false, "Notepad", (0, 0, 100, 100)));
        assert!(!window_is_eligible(1, true, false, true, "Notepad", (0, 0, 100, 100)));
        assert!(!window_is_eligible(1, true, false, false, "Progman", (0, 0, 100, 100)));
        assert!(!window_is_eligible(1, true, false, false, "Notepad", (10, 10, 10, 100)));
        assert!(!window_is_eligible(0, true, false, false, "Notepad", (0, 0, 100, 100)));
    }

    #[test]
    fn hwnd_dedupe_and_caps() {
        let mut seen = HashSet::new();
        assert!(accept_hwnd(&mut seen, 42));
        assert!(!accept_hwnd(&mut seen, 42));
        assert!(!accept_hwnd(&mut seen, 0));
        assert!(accept_hwnd(&mut seen, 43));

        let items = cap_items(vec![1, 2, 3, 4], 2);
        assert_eq!(items, vec![1, 2]);
        assert_eq!(cap_items(vec![1, 2], 0), Vec::<i32>::new());
    }

    #[test]
    fn default_caps_and_bounded_static_text_merge() {
        assert_eq!(DEFAULT_MAX_ITEMS, 250);
        assert_eq!(MAX_STATIC_TEXT_ITEMS, 30);

        let mk = |name: &str, is_static: bool| UiSnapshotItem {
            role: if is_static { "Text" } else { "Button" }.to_string(),
            name: name.to_string(),
            left: 0,
            top: 0,
            right: 50,
            bottom: 20,
            is_static,
            focused: false,
            is_enabled: true,
            checked: None,
            value: String::new(),
            source: "rust_uia".to_string(),
        };

        let static_items: Vec<_> = (0..40).map(|i| (i, mk(&format!("Txt{i}"), true))).collect();
        let interactive: Vec<_> = (40..50).map(|i| (i, mk(&format!("Btn{i}"), false))).collect();
        let merged = merge_bounded_ui_items(interactive, static_items, 20, MAX_STATIC_TEXT_ITEMS);
        assert_eq!(merged.len(), 20);
        assert_eq!(merged.iter().filter(|it| !it.is_static).count(), 10);
        assert_eq!(merged.iter().filter(|it| it.is_static).count(), 10);

        // Even with huge max_items, static text is capped at MAX_STATIC_TEXT_ITEMS (30)
        let static_many: Vec<_> = (0..50).map(|i| (i, mk(&format!("S{i}"), true))).collect();
        let inter_few = vec![(100, mk("Save", false))];
        let merged2 = merge_bounded_ui_items(inter_few, static_many, 250, MAX_STATIC_TEXT_ITEMS);
        assert_eq!(merged2.len(), 31);
        assert_eq!(merged2.iter().filter(|it| it.is_static).count(), 30);
        assert_eq!(merged2.last().unwrap().name, "Save");
    }

    #[test]
    fn deadline_comparison() {
        let now = Instant::now();
        assert!(!deadline_exceeded(now, now + Duration::from_millis(5)));
        assert!(deadline_exceeded(now + Duration::from_millis(10), now));
    }

    #[cfg(windows)]
    #[test]
    fn persistent_uia_worker_reuses_session_and_handles_invalid_hwnd() {
        assert!(extract_ui_snapshot(0, 100, 10, 50.0, false).is_err());
        // Query a real single top-level window (never GetDesktopWindow, which walks every OS app).
        let windows = list_windows_zorder(4);
        if let Some(win) = windows.first() {
            let r1 = extract_ui_snapshot(win.hwnd, 200, 20, 250.0, false);
            let r2 = extract_ui_snapshot(win.hwnd, 200, 20, 250.0, true);
            assert!(r1.is_ok(), "first snapshot failed for {}: {r1:?}", win.process_name);
            assert!(r2.is_ok(), "second snapshot failed for {}: {r2:?}", win.process_name);
        }
    }
}
