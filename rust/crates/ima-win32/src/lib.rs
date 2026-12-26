//! Native Windows background-engine primitives for IMA v3.
//!
//! Covers cross-process acting lock, takeover state machine, SendInput geometry/key
//! specs, hotkey formatting, and visual ChangeGate diffing.

pub mod acting_lock;
pub mod capture_fast;
pub mod change_gate;
pub mod input_win32;
pub mod perception;
pub mod takeover;
