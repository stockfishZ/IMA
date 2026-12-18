"""Unit tests for Apple Liquid Glass damped spring physics and screen edge snapping."""

from __future__ import annotations

import pytest

from ima.ui.spring_physics import (
    Spring1D,
    Spring2D,
    clamp_to_work_area,
    project_momentum,
    rubberband,
    snap_with_momentum,
)


def test_critically_damped_spring_converges_without_overshoot() -> None:
    spr = Spring1D(value=0.0, target=200.0, damping=1.0, response=0.35)
    max_seen = spr.value
    active = True
    for _ in range(120):
        active = spr.step(1.0 / 60.0)
        max_seen = max(max_seen, spr.value)
        if not active:
            break

    assert not active
    assert spr.value == pytest.approx(200.0, abs=1e-4)
    assert spr.velocity == 0.0
    assert max_seen <= 200.05


def test_underdamped_flick_spring_overshoots_then_settles() -> None:
    spr = Spring1D(value=0.0, target=200.0, velocity=1400.0, damping=0.8, response=0.35)
    max_seen = spr.value
    for _ in range(180):
        active = spr.step(1.0 / 60.0)
        max_seen = max(max_seen, spr.value)
        if not active:
            break

    assert max_seen > 200.5
    assert spr.value == pytest.approx(200.0, abs=1e-4)
    assert spr.velocity == 0.0


def test_interruptibility_preserves_presentation_value_and_velocity() -> None:
    spr = Spring1D(value=0.0, target=300.0, damping=1.0, response=0.35)
    for _ in range(8):
        spr.step(1.0 / 60.0)

    mid_value = spr.value
    mid_velocity = spr.velocity
    assert 0.0 < mid_value < 300.0
    assert mid_velocity > 0.0

    spr.retarget(50.0, damping=1.0, response=0.35)
    assert spr.value == pytest.approx(mid_value)
    assert spr.velocity == pytest.approx(mid_velocity)

    # First step continues smoothly from positive velocity before reversing
    spr.step(1.0 / 60.0)
    assert abs(spr.value - mid_value) < 30.0

    for _ in range(150):
        if not spr.step(1.0 / 60.0):
            break
    assert spr.value == pytest.approx(50.0, abs=1e-4)


def test_project_momentum_apple_exponential_decay() -> None:
    assert project_momentum(0.0, 0.998) == 0.0
    assert project_momentum(1000.0, 0.998) == pytest.approx(499.0, rel=1e-6)
    assert project_momentum(-500.0, 0.998) == pytest.approx(-249.5, rel=1e-6)


def test_rubberband_progressive_resistance() -> None:
    assert rubberband(0.0, 400.0) == 0.0
    small = rubberband(50.0, 400.0, 0.55)
    large = rubberband(500.0, 400.0, 0.55)
    huge = rubberband(50000.0, 400.0, 0.55)

    assert 0.0 < small < 50.0
    assert small < large < 400.0
    assert large < huge < 400.0
    assert rubberband(-120.0, 400.0, 0.55) == pytest.approx(-rubberband(120.0, 400.0, 0.55))


def test_reduced_motion_completes_immediately() -> None:
    spr = Spring1D(value=10.0, target=250.0, velocity=300.0)
    active = spr.step(1.0 / 60.0, reduced_motion=True)
    assert not active
    assert spr.value == 250.0
    assert spr.velocity == 0.0


def test_spring2d_independent_axes() -> None:
    spr2 = Spring2D(x=10.0, y=20.0)
    spr2.retarget(210.0, 120.0, vx=500.0, vy=-100.0, damping=0.8)
    assert spr2.x.velocity == 500.0
    assert spr2.y.velocity == -100.0

    for _ in range(180):
        if not spr2.step(1.0 / 60.0):
            break
    assert spr2.x.value == pytest.approx(210.0, abs=1e-4)
    assert spr2.y.value == pytest.approx(120.0, abs=1e-4)


def test_taskbar_clamp_and_momentum_edge_snap() -> None:
    work_area = (0, 0, 1920, 1032)  # 48px Windows 11 taskbar excluded
    orb_size = 96
    margin = 16.0

    # Dragging below taskbar clamps cleanly above work_area.bottom - orb_size - margin
    cx, cy = clamp_to_work_area(1850.0, 1020.0, orb_size=orb_size, work_area=work_area, margin=margin)
    assert cx == pytest.approx(1920 - 96 - 16)
    assert cy == pytest.approx(1032 - 96 - 16)

    # Strong rightward flick from left half throws orb to right edge with damping=0.8
    snap_x, snap_y, damping = snap_with_momentum(
        x=320.0,
        y=800.0,
        vx=2200.0,
        vy=1200.0,
        orb_size=orb_size,
        work_area=work_area,
        margin=margin,
    )
    assert snap_x == pytest.approx(1920 - 96 - 16)
    assert snap_y == pytest.approx(1032 - 96 - 16)
    assert damping == pytest.approx(0.8)

    # Gentle release below 160 px/s uses critically damped 1.0 and snaps to nearest edge
    gentle_x, gentle_y, gentle_damping = snap_with_momentum(
        x=320.0,
        y=400.0,
        vx=40.0,
        vy=10.0,
        orb_size=orb_size,
        work_area=work_area,
        margin=margin,
    )
    assert gentle_x == pytest.approx(16.0)
    assert 16.0 <= gentle_y <= 1032 - 96 - 16
    assert gentle_damping == pytest.approx(1.0)


def test_unit_scale_spring_animates_smoothly_before_settling() -> None:
    spr = Spring1D(
        value=1.0,
        target=0.94,
        damping=1.0,
        response=0.22,
        position_epsilon=0.002,
        velocity_epsilon=0.01,
    )
    assert not spr.is_settled
    assert spr.step(1.0 / 60.0) is True
    assert 0.94 < spr.value < 1.0
    for _ in range(120):
        if not spr.step(1.0 / 60.0):
            break
    assert spr.is_settled
    assert spr.value == pytest.approx(0.94, abs=1e-3)
