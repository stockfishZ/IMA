//! Pure human-takeover & Esc×2 kill-switch state machine matching `ima/actions/takeover.py`.

use std::collections::{HashSet, VecDeque};
use std::sync::Mutex;
use std::time::Instant;

use crate::input_win32::IMA_EVENT_TAG;

pub const VK_ESCAPE: u32 = 0x1B;

const MODIFIER_VKS: &[u32] = &[
    0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,
];

struct State {
    armed: bool,
    esc_down: bool,
    esc_times: VecDeque<f64>,
    motion_times: VecDeque<f64>,
    last_pos: Option<(i64, i64)>,
    held_keys: HashSet<u32>,
}

impl State {
    fn clear_transient(&mut self) {
        self.esc_down = false;
        self.esc_times.clear();
        self.motion_times.clear();
        self.last_pos = None;
        self.held_keys.clear();
    }
}

pub struct TakeoverDetector {
    esc_window_s: f64,
    motion_events: usize,
    motion_window_s: f64,
    motion_jitter_px: i64,
    ignore_modifier_keys: bool,
    origin: Instant,
    state: Mutex<State>,
}

impl TakeoverDetector {
    pub fn new(
        esc_window_s: f64,
        motion_events: usize,
        motion_window_s: f64,
        motion_jitter_px: i64,
        ignore_modifier_keys: bool,
        armed: bool,
    ) -> Self {
        Self {
            esc_window_s: esc_window_s.max(0.05),
            motion_events: motion_events.max(1),
            motion_window_s: motion_window_s.max(0.01),
            motion_jitter_px: motion_jitter_px.max(0),
            ignore_modifier_keys,
            origin: Instant::now(),
            state: Mutex::new(State {
                armed,
                esc_down: false,
                esc_times: VecDeque::new(),
                motion_times: VecDeque::new(),
                last_pos: None,
                held_keys: HashSet::new(),
            }),
        }
    }

    fn now_or(&self, now: Option<f64>) -> f64 {
        now.unwrap_or_else(|| self.origin.elapsed().as_secs_f64())
    }

    pub fn armed(&self) -> bool {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).armed
    }

    pub fn reset(&self) {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clear_transient();
    }

    pub fn set_armed(&self, armed: bool) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if armed != st.armed || !armed {
            st.clear_transient();
        }
        st.armed = armed;
    }

    pub fn on_key_event(
        &self,
        vk: u32,
        is_down: bool,
        extra_info: u64,
        now: Option<f64>,
    ) -> Option<&'static str> {
        if extra_info == IMA_EVENT_TAG {
            return None;
        }
        let ts = self.now_or(now);
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if !st.armed {
            return None;
        }
        if vk == VK_ESCAPE {
            if !is_down {
                st.esc_down = false;
                return None;
            }
            if st.esc_down {
                return None;
            }
            st.esc_down = true;
            while let Some(&front) = st.esc_times.front() {
                if (ts - front) > self.esc_window_s {
                    st.esc_times.pop_front();
                } else {
                    break;
                }
            }
            st.esc_times.push_back(ts);
            if st.esc_times.len() >= 2 {
                st.esc_times.clear();
                return Some("kill_esc");
            }
            return None;
        }

        if !is_down {
            st.held_keys.remove(&vk);
            return None;
        }
        if st.held_keys.contains(&vk) {
            return None;
        }
        st.held_keys.insert(vk);
        if self.ignore_modifier_keys && MODIFIER_VKS.contains(&vk) {
            return None;
        }
        Some("human_takeover_key")
    }

    pub fn on_mouse_move(
        &self,
        x: i64,
        y: i64,
        extra_info: u64,
        now: Option<f64>,
    ) -> Option<&'static str> {
        if extra_info == IMA_EVENT_TAG {
            return None;
        }
        let ts = self.now_or(now);
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if !st.armed {
            return None;
        }
        let jitter_sq = self.motion_jitter_px * self.motion_jitter_px;
        if let Some((lx, ly)) = st.last_pos {
            let dx = x - lx;
            let dy = y - ly;
            if dx * dx + dy * dy <= jitter_sq {
                return None;
            }
        }
        st.last_pos = Some((x, y));
        while let Some(&front) = st.motion_times.front() {
            if (ts - front) > self.motion_window_s {
                st.motion_times.pop_front();
            } else {
                break;
            }
        }
        st.motion_times.push_back(ts);
        if st.motion_times.len() >= self.motion_events {
            st.motion_times.clear();
            return Some("human_takeover_motion");
        }
        None
    }

    pub fn on_mouse_button(&self, extra_info: u64) -> Option<&'static str> {
        if extra_info == IMA_EVENT_TAG {
            return None;
        }
        let st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if !st.armed {
            return None;
        }
        Some("human_takeover_click")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ignores_tagged_and_handles_esc_double_tap_and_motion() {
        let d = TakeoverDetector::new(1.0, 3, 0.25, 3, false, true);
        assert_eq!(d.on_key_event(0x41, true, IMA_EVENT_TAG, Some(0.0)), None);
        assert_eq!(d.on_key_event(VK_ESCAPE, true, 0, Some(0.0)), None);
        // auto-repeat ignored
        assert_eq!(d.on_key_event(VK_ESCAPE, true, 0, Some(0.1)), None);
        d.on_key_event(VK_ESCAPE, false, 0, Some(0.2));
        assert_eq!(d.on_key_event(VK_ESCAPE, true, 0, Some(0.5)), Some("kill_esc"));

        // motion jitter ignored, 3 real moves trigger takeover
        assert_eq!(d.on_mouse_move(10, 10, 0, Some(1.0)), None);
        assert_eq!(d.on_mouse_move(12, 12, 0, Some(1.05)), None);
        assert_eq!(d.on_mouse_move(20, 10, 0, Some(1.1)), None);
        assert_eq!(d.on_mouse_move(30, 10, 0, Some(1.15)), Some("human_takeover_motion"));
    }
}
