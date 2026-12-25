//! Native Windows perception: z-order window enumeration, MSAA/UIA nudge, and
//! cached UI Automation snapshots. Mirrors `ima/vision/capture.py` window
//! discovery and `ima/vision/ui_elements.py` interactive role filtering.

use std::collections::HashSet;
use std::time::Instant;

pub const DEFAULT_MAX_VISITED: usize = 2000;
pub const DEFAULT_MAX_ITEMS: usize = 100;
pub const DEFAULT_TIMEOUT_MS: f64 = 250.0;
pub const MAX_NAME_LEN: usize = 80;

const UIA_TEXT_CONTROL_TYPE: i32 = 50020;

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
    pub source: String,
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

// ------------------------------------------------------------- Windows impl ---

#[cfg(windows)]
mod platform {
    use super::*;
    use std::ffi::c_void;
    use std::mem::size_of;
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
    use windows_sys::Win32::System::Threading::{
        GetCurrentProcessId, OpenProcess, QueryFullProcessImageNameW,
        PROCESS_QUERY_LIMITED_INFORMATION,
    };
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

    // Verified against Windows SDK UIAutomationClient.h (0..2 = IUnknown).
    const VT_QUERY_INTERFACE: usize = 0;
    const VT_RELEASE: usize = 2;
    const VT_UIA_ELEMENT_FROM_HANDLE: usize = 6;
    const VT_UIA_CREATE_CACHE_REQUEST: usize = 20;
    const VT_UIA_CREATE_TRUE_CONDITION: usize = 21;
    const VT_EL_FIND_ALL_BUILD_CACHE: usize = 8;
    const VT_EL_CACHED_CONTROL_TYPE: usize = 53;
    const VT_EL_CACHED_NAME: usize = 55;
    const VT_EL_CACHED_HAS_KEYBOARD_FOCUS: usize = 58;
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
    const UIA_IS_PASSWORD_PROPERTY_ID: i32 = 30019;
    const UIA_IS_OFFSCREEN_PROPERTY_ID: i32 = 30022;

    const TREE_SCOPE_DESCENDANTS: i32 = 4;
    const AUTOMATION_ELEMENT_MODE_NONE: i32 = 0;
    const OBJID_CLIENT: isize = -4;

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

    // --------------------------------------------------------- UIA snapshot ---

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
        let deadline = Instant::now() + Duration::from_secs_f64(ms / 1000.0);

        let _com = ComInit::new();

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
                let _ = put_transaction_timeout(uia2.0, 1200);
            }
        }
        if deadline_exceeded(Instant::now(), deadline) {
            return Ok(Vec::new());
        }

        unsafe {
            // Cache request: all props read in one cross-process RPC per element.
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
                UIA_IS_PASSWORD_PROPERTY_ID,
                UIA_IS_OFFSCREEN_PROPERTY_ID,
            ] {
                let hr = add_property(cache.0, prop);
                if hr != 0 {
                    return Err(format!("cache_add_property_failed: 0x{:08X}", hr as u32));
                }
            }
            let put_mode: unsafe extern "system" fn(ComPtr, i32) -> Hr =
                call(cache.0, VT_CACHE_PUT_ELEMENT_MODE);
            put_mode(cache.0, AUTOMATION_ELEMENT_MODE_NONE);

            let mut cond_raw: ComPtr = std::ptr::null_mut();
            let create_true: unsafe extern "system" fn(ComPtr, *mut ComPtr) -> Hr =
                call(uia.0, VT_UIA_CREATE_TRUE_CONDITION);
            let hr = create_true(uia.0, &mut cond_raw);
            if hr != 0 || cond_raw.is_null() {
                return Err(format!("true_condition_failed: 0x{:08X}", hr as u32));
            }
            let cond = ComGuard(cond_raw);

            let mut root_raw: ComPtr = std::ptr::null_mut();
            let elem_from_handle: unsafe extern "system" fn(ComPtr, HWND, *mut ComPtr) -> Hr =
                call(uia.0, VT_UIA_ELEMENT_FROM_HANDLE);
            let hr = elem_from_handle(uia.0, hwnd as HWND, &mut root_raw);
            if hr != 0 || root_raw.is_null() {
                return Err(format!("element_from_handle_failed: 0x{:08X}", hr as u32));
            }
            let root = ComGuard(root_raw);

            let mut arr_raw: ComPtr = std::ptr::null_mut();
            // Blocking cross-process call; bounded only by the deadline checked around the loop.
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
                cond.0,
                cache.0,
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

            let limit = (total as usize).min(max_visited);
            let get_el: unsafe extern "system" fn(ComPtr, i32, *mut ComPtr) -> Hr =
                call(arr.0, VT_ARR_GET_ELEMENT);
            let mut items: Vec<UiSnapshotItem> = Vec::new();
            for idx in 0..limit {
                if deadline_exceeded(Instant::now(), deadline) {
                    break;
                }
                let mut el_raw: ComPtr = std::ptr::null_mut();
                if get_el(arr.0, idx as i32, &mut el_raw) != 0 || el_raw.is_null() {
                    continue;
                }
                let el = ComGuard(el_raw);

                // Fail closed: if IsPassword cannot be read, skip the control entirely.
                if cached_bool(el.0, VT_EL_CACHED_IS_PASSWORD) != Some(false) {
                    continue;
                }
                if cached_bool(el.0, VT_EL_CACHED_IS_OFFSCREEN) == Some(true) {
                    continue;
                }
                let control_type = cached_control_type(el.0);
                let is_static = control_type == UIA_TEXT_CONTROL_TYPE;
                if !is_interactive_role(control_type)
                    && !(include_static_text && is_static)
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
                    include_static_text,
                ) else {
                    continue;
                };
                let focused = cached_bool(el.0, VT_EL_CACHED_HAS_KEYBOARD_FOCUS).unwrap_or(false);
                items.push(UiSnapshotItem {
                    role: role.to_string(),
                    name,
                    left,
                    top,
                    right,
                    bottom,
                    is_static,
                    focused,
                    source: "rust_uia".to_string(),
                });
                if items.len() >= max_items {
                    break;
                }
            }
            Ok(cap_items(items, max_items))
        }
    }
}

#[cfg(windows)]
pub use platform::{extract_ui_snapshot, list_windows_zorder, nudge_accessibility};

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
}

#[cfg(not(windows))]
pub use platform::{extract_ui_snapshot, list_windows_zorder, nudge_accessibility};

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
    fn deadline_comparison() {
        let now = Instant::now();
        assert!(!deadline_exceeded(now, now + Duration::from_millis(5)));
        assert!(deadline_exceeded(now + Duration::from_millis(10), now));
    }
}
