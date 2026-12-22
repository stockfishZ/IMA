//! Damped spring physics, momentum projection, rubber-banding, and work-area clamping.
//! Exact behavioral port of `ima/ui/spring_physics.py`.

use std::f64::consts::PI;

#[derive(Debug, Clone, PartialEq)]
pub struct Spring1D {
    pub value: f64,
    pub target: f64,
    pub velocity: f64,
    pub damping: f64,
    pub response: f64,
    pub position_epsilon: f64,
    pub velocity_epsilon: f64,
}

impl Default for Spring1D {
    fn default() -> Self {
        Self {
            value: 0.0,
            target: 0.0,
            velocity: 0.0,
            damping: 1.0,
            response: 0.35,
            position_epsilon: 0.05,
            velocity_epsilon: 0.25,
        }
    }
}

impl Spring1D {
    pub fn new(
        value: f64,
        target: f64,
        velocity: f64,
        damping: f64,
        response: f64,
        position_epsilon: f64,
        velocity_epsilon: f64,
    ) -> Self {
        Self {
            value,
            target,
            velocity,
            damping,
            response,
            position_epsilon,
            velocity_epsilon,
        }
    }

    pub fn is_settled(&self) -> bool {
        (self.value - self.target).abs() < self.position_epsilon
            && self.velocity.abs() < self.velocity_epsilon
    }

    pub fn retarget(
        &mut self,
        target: f64,
        damping: Option<f64>,
        response: Option<f64>,
        velocity: Option<f64>,
    ) {
        self.target = target;
        if let Some(d) = damping {
            self.damping = d;
        }
        if let Some(r) = response {
            self.response = r;
        }
        if let Some(v) = velocity {
            self.velocity = v;
        }
    }

    /// Advance spring by `dt` seconds; returns `true` while still animating.
    pub fn step(&mut self, dt: f64, reduced_motion: bool) -> bool {
        if reduced_motion {
            self.value = self.target;
            self.velocity = 0.0;
            return false;
        }

        if dt <= 0.0 {
            return !self.is_settled();
        }

        let max_sub_step = 0.004_f64;
        let mut remaining = dt.min(0.032_f64);
        let omega = (2.0 * PI) / self.response.max(0.08_f64);
        let k = omega * omega;
        let c = 2.0 * self.damping * omega;

        while remaining > 0.0 {
            let h = remaining.min(max_sub_step);
            let disp = self.value - self.target;
            let accel = -k * disp - c * self.velocity;
            self.velocity += accel * h;
            self.value += self.velocity * h;
            remaining -= h;
        }

        if self.is_settled() {
            self.value = self.target;
            self.velocity = 0.0;
            false
        } else {
            true
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Spring2D {
    pub x: Spring1D,
    pub y: Spring1D,
}

impl Default for Spring2D {
    fn default() -> Self {
        Self::new(0.0, 0.0, 1.0, 0.35)
    }
}

impl Spring2D {
    pub fn new(x: f64, y: f64, damping: f64, response: f64) -> Self {
        Self {
            x: Spring1D::new(x, x, 0.0, damping, response, 0.05, 0.25),
            y: Spring1D::new(y, y, 0.0, damping, response, 0.05, 0.25),
        }
    }

    pub fn set_value(&mut self, x: f64, y: f64, snap_target: bool) {
        self.x.value = x;
        self.y.value = y;
        if snap_target {
            self.x.target = x;
            self.y.target = y;
            self.x.velocity = 0.0;
            self.y.velocity = 0.0;
        }
    }

    pub fn retarget(
        &mut self,
        tx: f64,
        ty: f64,
        vx: Option<f64>,
        vy: Option<f64>,
        damping: Option<f64>,
        response: Option<f64>,
    ) {
        self.x.retarget(tx, damping, response, vx);
        self.y.retarget(ty, damping, response, vy);
    }

    pub fn step(&mut self, dt: f64, reduced_motion: bool) -> bool {
        let ax = self.x.step(dt, reduced_motion);
        let ay = self.y.step(dt, reduced_motion);
        ax || ay
    }

    pub fn position(&self) -> (f64, f64) {
        (self.x.value, self.y.value)
    }
}

pub fn project_momentum(velocity: f64, deceleration_rate: f64) -> f64 {
    if deceleration_rate >= 1.0 {
        0.0
    } else {
        (velocity / 1000.0) * deceleration_rate / (1.0 - deceleration_rate)
    }
}

pub fn rubberband(overshoot: f64, dim: f64, constant: f64) -> f64 {
    if dim <= 0.0 || overshoot == 0.0 {
        0.0
    } else {
        (overshoot * dim * constant) / (dim + constant * overshoot.abs())
    }
}

pub fn clamp_to_work_area(
    x: f64,
    y: f64,
    orb_size: f64,
    work_area: (i64, i64, i64, i64),
    margin: f64,
) -> (f64, f64) {
    let (left, top, right, bottom) = work_area;
    let min_x = left as f64 + margin;
    let max_x = min_x.max(right as f64 - orb_size - margin);
    let min_y = top as f64 + margin;
    let max_y = min_y.max(bottom as f64 - orb_size - margin);
    (x.clamp(min_x, max_x), y.clamp(min_y, max_y))
}

#[allow(clippy::too_many_arguments)]
pub fn snap_with_momentum(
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
    let (left, _top, right, _bottom) = work_area;
    let min_x = left as f64 + margin;
    let max_x = min_x.max(right as f64 - orb_size - margin);

    let proj_x = x + project_momentum(vx, deceleration_rate);
    let proj_y = y + project_momentum(vy, deceleration_rate);

    let mid_x = (left + right) as f64 * 0.5;
    let snap_x = if (proj_x + orb_size * 0.5) < mid_x {
        min_x
    } else {
        max_x
    };
    let (_, snap_y) = clamp_to_work_area(snap_x, proj_y, orb_size, work_area, margin);

    let damping = if vx.hypot(vy) > flick_threshold {
        0.8
    } else {
        1.0
    };
    (snap_x, snap_y, damping)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn spring_converges_and_snaps() {
        let mut s = Spring1D::new(0.0, 100.0, 0.0, 1.0, 0.35, 0.05, 0.25);
        for _ in 0..200 {
            if !s.step(0.016, false) {
                break;
            }
        }
        assert!(s.is_settled());
        assert_eq!(s.value, 100.0);
        assert_eq!(s.velocity, 0.0);
    }

    #[test]
    fn spring_reduced_motion_snaps_immediately() {
        let mut s = Spring2D::new(0.0, 0.0, 1.0, 0.35);
        s.retarget(50.0, 80.0, Some(10.0), Some(-5.0), None, None);
        assert!(!s.step(0.016, true));
        assert_eq!(s.position(), (50.0, 80.0));
    }

    #[test]
    fn clamp_and_snap() {
        let area = (0, 0, 1920, 1040);
        assert_eq!(clamp_to_work_area(-50.0, 2000.0, 64.0, area, 16.0), (16.0, 960.0));
        let (sx, sy, d) = snap_with_momentum(100.0, 500.0, 800.0, 0.0, 64.0, area, 16.0, 0.998, 160.0);
        assert_eq!(sx, 16.0);
        assert_eq!(sy, 500.0);
        assert_eq!(d, 0.8);
    }
}
