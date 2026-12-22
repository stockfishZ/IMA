//! Visual frame diffing / ChangeGate state machine matching `ima/vision/change_gate.py`.

/// Mean absolute difference between two equal-sized grayscale frames (returns 255.0 if `prev` is None).
pub fn diff_score_gray(prev: Option<&[u8]>, curr: &[u8]) -> f64 {
    let Some(a) = prev else {
        return 255.0;
    };
    if a.len() != curr.len() || curr.is_empty() {
        return 255.0;
    }
    let sum: u64 = a
        .iter()
        .zip(curr.iter())
        .map(|(&x, &y)| x.abs_diff(y) as u64)
        .sum();
    sum as f64 / curr.len() as f64
}

pub fn round4_even(v: f64) -> f64 {
    (v * 10_000.0).round_ties_even() / 10_000.0
}

pub struct ChangeGate {
    threshold: f64,
    heartbeat_s: Option<f64>,
    last_thumb: Option<Vec<u8>>,
    last_kept_t: Option<f64>,
}

impl ChangeGate {
    pub fn new(threshold: f64, heartbeat_s: Option<f64>) -> Self {
        Self {
            threshold,
            heartbeat_s,
            last_thumb: None,
            last_kept_t: None,
        }
    }

    pub fn reset(&mut self) {
        self.last_thumb = None;
        self.last_kept_t = None;
    }

    pub fn check_gray(&mut self, thumb: &[u8], now_s: f64) -> (bool, f64) {
        let mad = diff_score_gray(self.last_thumb.as_deref(), thumb);
        let pixel_changed = mad >= self.threshold;
        let heartbeat_due = match (self.last_kept_t, self.heartbeat_s) {
            (None, _) => true,
            (Some(last), Some(hb)) => (now_s - last) >= hb,
            (Some(_), None) => false,
        };
        let changed = pixel_changed || heartbeat_due;
        if changed {
            self.last_thumb = Some(thumb.to_vec());
            self.last_kept_t = Some(now_s);
        }
        (changed, round4_even(mad))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gates_identical_frames_and_honors_heartbeat() {
        let mut g = ChangeGate::new(1.5, Some(2.0));
        let f1 = vec![100u8; 64];
        assert_eq!(g.check_gray(&f1, 0.0), (true, 255.0));
        assert_eq!(g.check_gray(&f1, 0.5), (false, 0.0));
        assert_eq!(g.check_gray(&f1, 2.0), (true, 0.0));
        let f2 = vec![105u8; 64];
        assert_eq!(g.check_gray(&f2, 2.2), (true, 5.0));
    }
}
