"""Damped spring physics, momentum projection, rubber-banding, and taskbar clamping."""

from __future__ import annotations

from dataclasses import dataclass
import math

from ima.rust_bridge import rust_module


@dataclass(slots=True)
class Spring1D:
    """Single-axis damped harmonic spring parameterized by damping ratio and response."""

    value: float = 0.0
    target: float = 0.0
    velocity: float = 0.0
    damping: float = 1.0
    response: float = 0.35
    position_epsilon: float = 0.05
    velocity_epsilon: float = 0.25

    @property
    def is_settled(self) -> bool:
        return (
            abs(self.value - self.target) < self.position_epsilon
            and abs(self.velocity) < self.velocity_epsilon
        )

    def retarget(
        self,
        target: float,
        damping: float | None = None,
        response: float | None = None,
        velocity: float | None = None,
    ) -> None:
        """Redirect the spring cleanly while preserving live presentation value and velocity."""
        self.target = target
        if damping is not None:
            self.damping = damping
        if response is not None:
            self.response = response
        if velocity is not None:
            self.velocity = velocity

    def step(self, dt: float, reduced_motion: bool = False) -> bool:
        """Advance spring by dt seconds; returns True while still animating."""
        if reduced_motion:
            self.value = self.target
            self.velocity = 0.0
            return False

        if dt <= 0.0:
            return not self.is_settled

        max_sub_step = 0.004
        remaining = min(dt, 0.032)
        omega = (2.0 * math.pi) / max(0.08, self.response)
        k = omega * omega
        c = 2.0 * self.damping * omega

        while remaining > 0.0:
            h = min(remaining, max_sub_step)
            disp = self.value - self.target
            accel = -k * disp - c * self.velocity
            self.velocity += accel * h
            self.value += self.velocity * h
            remaining -= h

        if self.is_settled:
            self.value = self.target
            self.velocity = 0.0
            return False
        return True


class Spring2D:
    """Independent X and Y springs for 2D direct manipulation without axis desync."""

    def __init__(
        self,
        x: float = 0.0,
        y: float = 0.0,
        damping: float = 1.0,
        response: float = 0.35,
    ) -> None:
        self.x = Spring1D(value=x, target=x, velocity=0.0, damping=damping, response=response)
        self.y = Spring1D(value=y, target=y, velocity=0.0, damping=damping, response=response)

    def set_value(self, x: float, y: float, snap_target: bool = False) -> None:
        self.x.value = x
        self.y.value = y
        if snap_target:
            self.x.target = x
            self.y.target = y
            self.x.velocity = 0.0
            self.y.velocity = 0.0

    def retarget(
        self,
        tx: float,
        ty: float,
        vx: float | None = None,
        vy: float | None = None,
        damping: float | None = None,
        response: float | None = None,
    ) -> None:
        self.x.retarget(tx, damping=damping, response=response, velocity=vx)
        self.y.retarget(ty, damping=damping, response=response, velocity=vy)

    def step(self, dt: float, reduced_motion: bool = False) -> bool:
        ax = self.x.step(dt, reduced_motion=reduced_motion)
        ay = self.y.step(dt, reduced_motion=reduced_motion)
        return ax or ay

    @property
    def position(self) -> tuple[float, float]:
        return (self.x.value, self.y.value)


def project_momentum(velocity: float, deceleration_rate: float = 0.998) -> float:
    """Apple WWDC 2018 exponential deceleration projection in pixels."""
    rs = rust_module()
    if rs is not None:
        return rs.project_momentum(velocity, deceleration_rate)
    if deceleration_rate >= 1.0:
        return 0.0
    return (velocity / 1000.0) * deceleration_rate / (1.0 - deceleration_rate)


def rubberband(overshoot: float, dim: float, constant: float = 0.55) -> float:
    """Progressive non-linear boundary resistance when dragging past screen edges."""
    rs = rust_module()
    if rs is not None:
        return rs.rubberband(overshoot, dim, constant)
    if dim <= 0.0 or overshoot == 0.0:
        return 0.0
    return (overshoot * dim * constant) / (dim + constant * abs(overshoot))


def clamp_to_work_area(
    x: float,
    y: float,
    orb_size: float,
    work_area: tuple[int, int, int, int],
    margin: float = 16.0,
) -> tuple[float, float]:
    """Clamp orb origin strictly inside work_area (left, top, right, bottom) above taskbar."""
    rs = rust_module()
    if rs is not None:
        return rs.clamp_to_work_area(x, y, orb_size, work_area, margin)
    left, top, right, bottom = work_area
    min_x = left + margin
    max_x = max(min_x, right - orb_size - margin)
    min_y = top + margin
    max_y = max(min_y, bottom - orb_size - margin)
    return (
        max(min_x, min(max_x, x)),
        max(min_y, min(max_y, y)),
    )


def snap_with_momentum(
    x: float,
    y: float,
    vx: float,
    vy: float,
    orb_size: float,
    work_area: tuple[int, int, int, int],
    margin: float = 16.0,
    deceleration_rate: float = 0.998,
    flick_threshold: float = 160.0,
) -> tuple[float, float, float]:
    """Project release momentum, snap to nearest safe horizontal edge, and pick damping."""
    rs = rust_module()
    if rs is not None:
        return rs.snap_with_momentum(
            x, y, vx, vy, orb_size, work_area, margin, deceleration_rate, flick_threshold
        )
    left, top, right, bottom = work_area
    min_x = left + margin
    max_x = max(min_x, right - orb_size - margin)

    proj_x = x + project_momentum(vx, deceleration_rate)
    proj_y = y + project_momentum(vy, deceleration_rate)

    mid_x = (left + right) * 0.5
    snap_x = min_x if (proj_x + orb_size * 0.5) < mid_x else max_x
    _, snap_y = clamp_to_work_area(snap_x, proj_y, orb_size, work_area, margin=margin)

    damping = 0.8 if math.hypot(vx, vy) > flick_threshold else 1.0
    return (snap_x, snap_y, damping)
