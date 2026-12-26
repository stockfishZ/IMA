//! PyO3 bridge exposing `ima-core`, `ima-win32`, and `ima-audio` as `_ima_rust` for IMA v3.

use ima_audio::{
    recorder as audio_recorder, ring_buffer as audio_ring, speech_filter as audio_speech,
    stt as audio_stt,
};
use ima_core::{memory_store, policy_core, privacy_guard, spring_physics, visual_notes};
use ima_win32::{
    acting_lock as win_lock, capture_fast as win_capture, change_gate as win_gate,
    input_win32 as win_input, perception as win_perception, takeover as win_takeover,
};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

// ------------------------------------------------------------ spring_physics ---

#[pyclass(name = "Spring1D")]
struct PySpring1D {
    inner: spring_physics::Spring1D,
}

#[pymethods]
impl PySpring1D {
    #[new]
    #[pyo3(signature = (value=0.0, target=0.0, velocity=0.0, damping=1.0, response=0.35, position_epsilon=0.05, velocity_epsilon=0.25))]
    fn new(
        value: f64,
        target: f64,
        velocity: f64,
        damping: f64,
        response: f64,
        position_epsilon: f64,
        velocity_epsilon: f64,
    ) -> Self {
        Self {
            inner: spring_physics::Spring1D::new(
                value,
                target,
                velocity,
                damping,
                response,
                position_epsilon,
                velocity_epsilon,
            ),
        }
    }

    #[getter]
    fn value(&self) -> f64 { self.inner.value }
    #[setter]
    fn set_value(&mut self, v: f64) { self.inner.value = v; }
    #[getter]
    fn target(&self) -> f64 { self.inner.target }
    #[setter]
    fn set_target(&mut self, v: f64) { self.inner.target = v; }
    #[getter]
    fn velocity(&self) -> f64 { self.inner.velocity }
    #[setter]
    fn set_velocity(&mut self, v: f64) { self.inner.velocity = v; }
    #[getter]
    fn damping(&self) -> f64 { self.inner.damping }
    #[setter]
    fn set_damping(&mut self, v: f64) { self.inner.damping = v; }
    #[getter]
    fn response(&self) -> f64 { self.inner.response }
    #[setter]
    fn set_response(&mut self, v: f64) { self.inner.response = v; }
    #[getter]
    fn is_settled(&self) -> bool { self.inner.is_settled() }

    #[pyo3(signature = (target, damping=None, response=None, velocity=None))]
    fn retarget(
        &mut self,
        target: f64,
        damping: Option<f64>,
        response: Option<f64>,
        velocity: Option<f64>,
    ) {
        self.inner.retarget(target, damping, response, velocity);
    }

    #[pyo3(signature = (dt, reduced_motion=false))]
    fn step(&mut self, dt: f64, reduced_motion: bool) -> bool {
        self.inner.step(dt, reduced_motion)
    }
}

#[pyfunction]
#[pyo3(signature = (velocity, deceleration_rate=0.998))]
fn project_momentum(velocity: f64, deceleration_rate: f64) -> f64 {
    spring_physics::project_momentum(velocity, deceleration_rate)
}

#[pyfunction]
#[pyo3(signature = (overshoot, dim, constant=0.55))]
fn rubberband(overshoot: f64, dim: f64, constant: f64) -> f64 {
    spring_physics::rubberband(overshoot, dim, constant)
}

#[pyfunction]
#[pyo3(signature = (x, y, orb_size, work_area, margin=16.0))]
fn clamp_to_work_area(
    x: f64,
    y: f64,
    orb_size: f64,
    work_area: (i64, i64, i64, i64),
    margin: f64,
) -> (f64, f64) {
    spring_physics::clamp_to_work_area(x, y, orb_size, work_area, margin)
}

#[pyfunction]
#[pyo3(signature = (x, y, vx, vy, orb_size, work_area, margin=16.0, deceleration_rate=0.998, flick_threshold=160.0))]
#[allow(clippy::too_many_arguments)]
fn snap_with_momentum(
    x: f64,
    y: f64,
    vx: f64,
    vy: f64,
    orb_size: f64,
    work_area: (i64, i64, i64, i64),
    margin: f64,
    deceleration_rate: f64,
    flick_threshold: f64,
) -> (f64, f64, f64) {
    spring_physics::snap_with_momentum(
        x,
        y,
        vx,
        vy,
        orb_size,
        work_area,
        margin,
        deceleration_rate,
        flick_threshold,
    )
}

// ------------------------------------------------------------ privacy_guard ---

#[pyfunction]
fn privacy_fold(text: &str) -> String {
    privacy_guard::fold(text)
}

#[pyfunction]
fn privacy_exe_stem(process_name: &str) -> String {
    privacy_guard::exe_stem(process_name)
}

#[pyclass(name = "PrivacyGuard")]
struct PyPrivacyGuard {
    inner: privacy_guard::PrivacyGuard,
}

#[pymethods]
impl PyPrivacyGuard {
    #[new]
    fn new(blocked_processes: Vec<String>, blocked_title_keywords: Vec<String>) -> Self {
        Self {
            inner: privacy_guard::PrivacyGuard::new(blocked_processes, blocked_title_keywords),
        }
    }

    #[getter]
    fn manual_shield(&self) -> bool {
        self.inner.manual_shield()
    }

    fn set_manual_shield(&self, enabled: bool) {
        self.inner.set_manual_shield(enabled);
    }

    fn check_window(&self, process_name: &str, window_title: &str) -> (bool, Option<String>) {
        self.inner.check_window(process_name, window_title)
    }
}

// ------------------------------------------------------------ visual_notes ---

#[pyfunction]
fn estimate_tokens(text: &str) -> usize {
    visual_notes::estimate_tokens(text)
}

#[pyfunction]
fn extract_entities<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (k, v) in visual_notes::extract_entities(text) {
        dict.set_item(k, v)?;
    }
    Ok(dict)
}

#[pyfunction]
fn summarize_note(text: &str) -> String {
    visual_notes::summarize(text)
}

// ------------------------------------------------------------ policy_core ---

#[pyfunction]
fn policy_deobfuscate(cmd: &str) -> String {
    policy_core::deobfuscate(cmd)
}

#[pyfunction]
fn policy_match_tier3(cmd: &str) -> Option<&'static str> {
    policy_core::match_tier3_pattern(cmd)
}

#[pyfunction]
fn policy_is_safe_auto_open_app(raw_app: &str) -> bool {
    policy_core::is_safe_auto_open_app(raw_app)
}

#[pyfunction]
fn policy_is_admin_console_exe(process_name: &str) -> bool {
    policy_core::is_admin_console_exe(process_name)
}

#[pyfunction]
fn policy_is_risky_control_label(text: &str) -> bool {
    policy_core::is_risky_control_label(text)
}

#[pyfunction]
fn policy_is_password_field_label(text: &str) -> bool {
    policy_core::is_password_field_label(text)
}

#[pyfunction]
fn policy_normalize_hotkey_parts(parts: Vec<String>) -> String {
    policy_core::normalize_hotkey_parts(&parts)
}

// ------------------------------------------------------------ memory_store ---

#[pyfunction]
fn build_fts_query(query: &str) -> Option<String> {
    memory_store::build_fts_query(query)
}

fn db_err(e: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(e.to_string())
}

#[pyclass(name = "MemoryStore")]
struct PyMemoryStore {
    inner: memory_store::MemoryStore,
}

#[pymethods]
impl PyMemoryStore {
    #[new]
    fn new(db_path: String) -> PyResult<Self> {
        Ok(Self {
            inner: memory_store::MemoryStore::open(db_path).map_err(db_err)?,
        })
    }

    fn close(&self) {
        self.inner.close();
    }

    #[pyo3(signature = (title="New session", session_id=None))]
    fn create_session(&self, title: &str, session_id: Option<&str>) -> PyResult<String> {
        self.inner.create_session(title, session_id).map_err(db_err)
    }

    #[pyo3(signature = (limit=50))]
    fn list_sessions<'py>(&self, py: Python<'py>, limit: i64) -> PyResult<Bound<'py, PyList>> {
        let rows = self.inner.list_sessions(limit).map_err(db_err)?;
        let out = PyList::empty(py);
        for r in rows {
            let d = PyDict::new(py);
            d.set_item("id", r.id)?;
            d.set_item("title", r.title)?;
            d.set_item("created_at", r.created_at)?;
            d.set_item("updated_at", r.updated_at)?;
            out.append(d)?;
        }
        Ok(out)
    }

    fn delete_session(&self, session_id: &str) -> PyResult<()> {
        self.inner.delete_session(session_id).map_err(db_err)
    }

    #[pyo3(signature = (session_id, role, content, spoken_summary=None, has_image=false, screenshot_path=None, app_name=None, window_title=None, created_at=None, message_id=None))]
    #[allow(clippy::too_many_arguments)]
    fn add_message(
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
    ) -> PyResult<String> {
        self.inner
            .add_message(
                session_id,
                role,
                content,
                spoken_summary,
                has_image,
                screenshot_path,
                app_name,
                window_title,
                created_at,
                message_id,
            )
            .map_err(db_err)
    }

    #[pyo3(signature = (query, limit=10, session_id=None))]
    fn search_messages<'py>(
        &self,
        py: Python<'py>,
        query: &str,
        limit: i64,
        session_id: Option<&str>,
    ) -> PyResult<Bound<'py, PyList>> {
        let hits = self
            .inner
            .search_messages(query, limit, session_id)
            .map_err(db_err)?;
        let out = PyList::empty(py);
        for h in hits {
            let d = PyDict::new(py);
            d.set_item("message_id", h.message_id)?;
            d.set_item("session_id", h.session_id)?;
            d.set_item("role", h.role)?;
            d.set_item("content", h.content)?;
            d.set_item("created_at", h.created_at)?;
            d.set_item("app_name", h.app_name)?;
            d.set_item("window_title", h.window_title)?;
            out.append(d)?;
        }
        Ok(out)
    }

    #[pyo3(signature = (session_id, visual_note_id, label=None))]
    fn toggle_pin(&self, session_id: &str, visual_note_id: &str, label: Option<&str>) -> PyResult<bool> {
        self.inner
            .toggle_pin(session_id, visual_note_id, label)
            .map_err(db_err)
    }
}

// ------------------------------------------------------------ ima-win32 ---

#[pyclass(name = "ActingLock")]
struct PyActingLock {
    inner: win_lock::ActingLock,
}

#[pymethods]
impl PyActingLock {
    #[new]
    fn new(path: String) -> Self {
        Self {
            inner: win_lock::ActingLock::new(path),
        }
    }

    #[getter]
    fn is_held(&self) -> bool {
        self.inner.is_held()
    }

    fn acquire(&self) -> bool {
        self.inner.acquire()
    }

    fn release(&self) {
        self.inner.release();
    }
}

#[pyclass(name = "TakeoverDetector")]
struct PyTakeoverDetector {
    inner: win_takeover::TakeoverDetector,
}

#[pymethods]
impl PyTakeoverDetector {
    #[new]
    #[pyo3(signature = (*, esc_window_s=1.0, motion_events=3, motion_window_s=0.25, motion_jitter_px=3, ignore_modifier_keys=false, armed=true))]
    fn new(
        esc_window_s: f64,
        motion_events: usize,
        motion_window_s: f64,
        motion_jitter_px: i64,
        ignore_modifier_keys: bool,
        armed: bool,
    ) -> Self {
        Self {
            inner: win_takeover::TakeoverDetector::new(
                esc_window_s,
                motion_events,
                motion_window_s,
                motion_jitter_px,
                ignore_modifier_keys,
                armed,
            ),
        }
    }

    #[getter]
    fn armed(&self) -> bool {
        self.inner.armed()
    }

    fn reset(&self) {
        self.inner.reset();
    }

    fn set_armed(&self, armed: bool) {
        self.inner.set_armed(armed);
    }

    #[pyo3(signature = (vk, *, is_down, extra_info=0, now=None))]
    fn on_key_event(
        &self,
        vk: u32,
        is_down: bool,
        extra_info: u64,
        now: Option<f64>,
    ) -> Option<&'static str> {
        self.inner.on_key_event(vk, is_down, extra_info, now)
    }

    #[pyo3(signature = (x, y, *, extra_info=0, now=None))]
    fn on_mouse_move(
        &self,
        x: i64,
        y: i64,
        extra_info: u64,
        now: Option<f64>,
    ) -> Option<&'static str> {
        self.inner.on_mouse_move(x, y, extra_info, now)
    }

    #[pyo3(signature = (*, extra_info=0))]
    fn on_mouse_button(&self, extra_info: u64) -> Option<&'static str> {
        self.inner.on_mouse_button(extra_info)
    }
}

#[pyfunction]
fn normalize_virtual_desktop(x: i64, y: i64, vx: i64, vy: i64, vw: i64, vh: i64) -> (i64, i64) {
    win_input::normalize_virtual_desktop(x, y, vx, vy, vw, vh)
}

#[pyfunction]
fn parse_hotkey_spec_str(spec: &str) -> PyResult<Vec<(u32, bool)>> {
    win_input::parse_hotkey_spec_str(spec).map_err(PyValueError::new_err)
}

#[pyfunction]
fn parse_hotkey_tokens(parts: Vec<String>) -> PyResult<Vec<(u32, bool)>> {
    win_input::parse_hotkey_tokens(&parts).map_err(PyValueError::new_err)
}

#[pyfunction]
fn utf16_key_units(text: &str) -> Vec<(String, Option<u32>)> {
    win_input::utf16_key_units(text)
}

#[pyfunction]
fn format_vk_label(vk: u32) -> String {
    win_input::format_vk_label(vk)
}

#[pyfunction]
#[pyo3(signature = (text, chunk_size=24))]
fn send_text_batched(py: Python<'_>, text: &str, chunk_size: usize) -> PyResult<usize> {
    py.allow_threads(|| win_input::send_text_batched(text, chunk_size))
        .map_err(PyRuntimeError::new_err)
}

#[pyfunction]
#[pyo3(signature = (prev, curr))]
fn diff_score_gray(prev: Option<&[u8]>, curr: &[u8]) -> f64 {
    win_gate::diff_score_gray(prev, curr)
}

#[pyclass(name = "GrayChangeGate")]
struct PyGrayChangeGate {
    inner: std::sync::Mutex<win_gate::ChangeGate>,
}

#[pymethods]
impl PyGrayChangeGate {
    #[new]
    #[pyo3(signature = (threshold=1.5, heartbeat_s=Some(2.0)))]
    fn new(threshold: f64, heartbeat_s: Option<f64>) -> Self {
        Self {
            inner: std::sync::Mutex::new(win_gate::ChangeGate::new(threshold, heartbeat_s)),
        }
    }

    fn reset(&self) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).reset();
    }

    fn check_gray(&self, thumb: &[u8], now_s: f64) -> (bool, f64) {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .check_gray(thumb, now_s)
    }
}

#[pyfunction]
#[pyo3(signature = (max_windows=32))]
fn list_windows_zorder<'py>(
    py: Python<'py>,
    max_windows: usize,
) -> PyResult<Bound<'py, PyList>> {
    let windows = py.allow_threads(|| win_perception::list_windows_zorder(max_windows));
    let out = PyList::empty(py);
    for w in windows {
        let d = PyDict::new(py);
        d.set_item("hwnd", w.hwnd)?;
        d.set_item("title", w.title)?;
        d.set_item("process_name", w.process_name)?;
        d.set_item("rect", w.rect)?;
        d.set_item("z_index", w.z_index)?;
        out.append(d)?;
    }
    Ok(out)
}

#[pyfunction]
#[pyo3(signature = (hwnd, max_visited=2000, max_items=100, timeout_ms=250.0, include_static_text=false))]
fn extract_ui_snapshot<'py>(
    py: Python<'py>,
    hwnd: isize,
    max_visited: usize,
    max_items: usize,
    timeout_ms: f64,
    include_static_text: bool,
) -> PyResult<Bound<'py, PyList>> {
    let items = py
        .allow_threads(|| {
            win_perception::extract_ui_snapshot(
                hwnd,
                max_visited,
                max_items,
                timeout_ms,
                include_static_text,
            )
        })
        .map_err(PyRuntimeError::new_err)?;
    let out = PyList::empty(py);
    for it in items {
        let d = PyDict::new(py);
        d.set_item("role", it.role)?;
        d.set_item("name", it.name)?;
        d.set_item("left", it.left)?;
        d.set_item("top", it.top)?;
        d.set_item("right", it.right)?;
        d.set_item("bottom", it.bottom)?;
        d.set_item("is_static", it.is_static)?;
        d.set_item("focused", it.focused)?;
        d.set_item("is_enabled", it.is_enabled)?;
        d.set_item("checked", it.checked)?;
        d.set_item("value", it.value)?;
        d.set_item("source", it.source)?;
        out.append(d)?;
    }
    Ok(out)
}

#[pyfunction]
#[pyo3(signature = (bgra, width, height))]
fn ocr_image_bgra<'py>(
    py: Python<'py>,
    bgra: &[u8],
    width: u32,
    height: u32,
) -> PyResult<Bound<'py, PyList>> {
    let spans = py.allow_threads(|| win_perception::ocr_image_bgra(bgra, width, height));
    let out = PyList::empty(py);
    for s in spans {
        let d = PyDict::new(py);
        d.set_item("text", s.text)?;
        d.set_item("left", s.left)?;
        d.set_item("top", s.top)?;
        d.set_item("right", s.right)?;
        d.set_item("bottom", s.bottom)?;
        out.append(d)?;
    }
    Ok(out)
}

#[pyfunction]
#[pyo3(signature = (hwnd, timeout_ms=250))]
fn nudge_accessibility(py: Python<'_>, hwnd: isize, timeout_ms: u32) -> bool {
    py.allow_threads(|| win_perception::nudge_accessibility(hwnd, timeout_ms))
}

#[pyfunction]
fn capture_region_bgra<'py>(
    py: Python<'py>,
    left: i32,
    top: i32,
    width: i32,
    height: i32,
) -> PyResult<Bound<'py, PyBytes>> {
    let bgra = py
        .allow_threads(|| win_capture::capture_region_bgra(left, top, width, height))
        .map_err(PyRuntimeError::new_err)?;
    Ok(PyBytes::new(py, &bgra))
}

// ------------------------------------------------------------ ima-audio ---

#[pyclass(name = "AudioRingBuffer")]
struct PyAudioRingBuffer {
    inner: audio_ring::AudioRingBuffer,
}

#[pymethods]
impl PyAudioRingBuffer {
    #[new]
    #[pyo3(signature = (capacity_samples=32000, sample_rate=16000))]
    fn new(capacity_samples: usize, sample_rate: u32) -> Self {
        Self {
            inner: audio_ring::AudioRingBuffer::new(capacity_samples, sample_rate),
        }
    }

    #[getter]
    fn capacity(&self) -> usize {
        self.inner.capacity()
    }

    #[getter]
    fn sample_rate(&self) -> u32 {
        self.inner.sample_rate()
    }

    fn push_bytes(&self, pcm_bytes: &[u8]) {
        self.inner.push_bytes(pcm_bytes);
    }

    fn push_samples(&self, samples: Vec<i16>) {
        self.inner.push_samples(&samples);
    }

    fn snapshot_last_ms(&self, ms: u32) -> Vec<i16> {
        self.inner.snapshot_last_ms(ms)
    }

    fn snapshot_all(&self) -> Vec<i16> {
        self.inner.snapshot_all()
    }

    fn snapshot_last_ms_bytes<'py>(&self, py: Python<'py>, ms: u32) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.inner.snapshot_last_ms_bytes(ms))
    }

    fn snapshot_all_bytes<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.inner.snapshot_all_bytes())
    }

    fn clear(&self) {
        self.inner.clear();
    }

    fn len(&self) -> usize {
        self.inner.len()
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

#[pyfunction]
fn rms_level_i16_bytes(pcm_bytes: &[u8]) -> f32 {
    audio_ring::rms_level_i16_bytes(pcm_bytes)
}

#[pyfunction]
#[pyo3(signature = (pcm, sample_rate=16000, channels=1))]
fn pcm16_to_wav<'py>(
    py: Python<'py>,
    pcm: &[u8],
    sample_rate: u32,
    channels: u16,
) -> Bound<'py, PyBytes> {
    PyBytes::new(py, &audio_recorder::pcm16_to_wav(pcm, sample_rate, channels))
}

#[pyfunction]
fn rms_level_i16(samples: Vec<i16>) -> f64 {
    audio_recorder::rms_level(&samples)
}

#[pyfunction]
fn rms_dbfs_i16(samples: Vec<i16>) -> f64 {
    audio_recorder::rms_dbfs(&samples)
}

#[pyfunction]
#[pyo3(signature = (samples, target_peak=0.85, max_gain=12.0, min_peak=0.0015))]
fn normalize_pcm16_i16(
    samples: Vec<i16>,
    target_peak: f32,
    max_gain: f32,
    min_peak: f32,
) -> Vec<i16> {
    audio_recorder::normalize_pcm16(&samples, target_peak, max_gain, min_peak)
}

#[pyfunction]
fn clean_whisper_text(text: &str) -> String {
    audio_stt::clean_whisper_text(text)
}

#[pyfunction]
#[pyo3(signature = (wav_bytes, target_sr=16000))]
fn decode_wav_to_float32(wav_bytes: &[u8], target_sr: u32) -> PyResult<(Vec<f32>, u32)> {
    audio_stt::decode_wav_to_float32(wav_bytes, target_sr).map_err(PyValueError::new_err)
}

#[pyfunction]
fn filter_for_speech_core(text: &str) -> String {
    audio_speech::filter_for_speech_core(text)
}

#[pyfunction]
fn strip_fenced_blocks(text: &str) -> String {
    audio_speech::strip_fenced_blocks(text)
}

#[pyfunction]
fn is_safe_split_prefix(prefix: &str) -> bool {
    audio_speech::is_safe_split_prefix(prefix)
}

#[pymodule]
fn _ima_rust(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // ima-core
    m.add_class::<PySpring1D>()?;
    m.add_function(wrap_pyfunction!(project_momentum, m)?)?;
    m.add_function(wrap_pyfunction!(rubberband, m)?)?;
    m.add_function(wrap_pyfunction!(clamp_to_work_area, m)?)?;
    m.add_function(wrap_pyfunction!(snap_with_momentum, m)?)?;

    m.add_class::<PyPrivacyGuard>()?;
    m.add_function(wrap_pyfunction!(privacy_fold, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_exe_stem, m)?)?;

    m.add_function(wrap_pyfunction!(estimate_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(extract_entities, m)?)?;
    m.add_function(wrap_pyfunction!(summarize_note, m)?)?;

    m.add_function(wrap_pyfunction!(policy_deobfuscate, m)?)?;
    m.add_function(wrap_pyfunction!(policy_match_tier3, m)?)?;
    m.add_function(wrap_pyfunction!(policy_is_safe_auto_open_app, m)?)?;
    m.add_function(wrap_pyfunction!(policy_is_admin_console_exe, m)?)?;
    m.add_function(wrap_pyfunction!(policy_is_risky_control_label, m)?)?;
    m.add_function(wrap_pyfunction!(policy_is_password_field_label, m)?)?;
    m.add_function(wrap_pyfunction!(policy_normalize_hotkey_parts, m)?)?;

    m.add_class::<PyMemoryStore>()?;
    m.add_function(wrap_pyfunction!(build_fts_query, m)?)?;

    // ima-win32
    m.add("IMA_EVENT_TAG", win_input::IMA_EVENT_TAG)?;
    m.add_class::<PyActingLock>()?;
    m.add_class::<PyTakeoverDetector>()?;
    m.add_class::<PyGrayChangeGate>()?;
    m.add_function(wrap_pyfunction!(normalize_virtual_desktop, m)?)?;
    m.add_function(wrap_pyfunction!(parse_hotkey_spec_str, m)?)?;
    m.add_function(wrap_pyfunction!(parse_hotkey_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(utf16_key_units, m)?)?;
    m.add_function(wrap_pyfunction!(format_vk_label, m)?)?;
    m.add_function(wrap_pyfunction!(send_text_batched, m)?)?;
    m.add_function(wrap_pyfunction!(diff_score_gray, m)?)?;
    m.add_function(wrap_pyfunction!(list_windows_zorder, m)?)?;
    m.add_function(wrap_pyfunction!(extract_ui_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(ocr_image_bgra, m)?)?;
    m.add_function(wrap_pyfunction!(nudge_accessibility, m)?)?;
    m.add_function(wrap_pyfunction!(capture_region_bgra, m)?)?;

    // ima-audio
    m.add_class::<PyAudioRingBuffer>()?;
    m.add_function(wrap_pyfunction!(pcm16_to_wav, m)?)?;
    m.add_function(wrap_pyfunction!(rms_level_i16, m)?)?;
    m.add_function(wrap_pyfunction!(rms_level_i16_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(rms_dbfs_i16, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_pcm16_i16, m)?)?;
    m.add_function(wrap_pyfunction!(clean_whisper_text, m)?)?;
    m.add_function(wrap_pyfunction!(decode_wav_to_float32, m)?)?;
    m.add_function(wrap_pyfunction!(filter_for_speech_core, m)?)?;
    m.add_function(wrap_pyfunction!(strip_fenced_blocks, m)?)?;
    m.add_function(wrap_pyfunction!(is_safe_split_prefix, m)?)?;
    Ok(())
}
