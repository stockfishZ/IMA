//! Pure, cross-platform Rust core engine for IMA v3.
//!
//! Zero Qt, PyO3, or OS-UI dependencies so every unit can be tested standalone
//! with `cargo test` and bridged cleanly into Python via `ima-py`.

pub mod memory_store;
pub mod policy_core;
pub mod privacy_guard;
pub mod spring_physics;
pub mod visual_notes;
