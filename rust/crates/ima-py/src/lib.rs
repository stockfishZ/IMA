//! PyO3 bridge exposing `ima-core` as `_ima_rust` for IMA v3.

use ima_core::{memory_store, policy_core, privacy_guard, spring_physics, visual_notes};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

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

#[pymodule]
fn _ima_rust(m: &Bound<'_, PyModule>) -> PyResult<()> {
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
    Ok(())
}
