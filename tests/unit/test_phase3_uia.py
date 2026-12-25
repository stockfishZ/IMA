"""Phase 3 UIA hardening: slow-UIA per-hwnd backoff and password-safe point probe."""

from __future__ import annotations

import contextlib
import ctypes
import sys
from typing import Any

import pytest

import ima.vision.ui_elements as ui_mod


def test_slow_uia_rust_marks_hwnd_backoff_and_skips_until_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_uia_slow_until", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)

    now = {"t": 1000.0}
    monkeypatch.setattr(ui_mod.time, "monotonic", lambda: now["t"])

    rust_calls: list[int] = []
    slow_rust = {"slow": True}

    class _Rust:
        def extract_ui_snapshot(self, hwnd: int, **kwargs: Any) -> list[Any]:
            rust_calls.append(hwnd)
            if slow_rust["slow"]:
                now["t"] += 1.5  # simulated slow cross-process UIA call
            return []

    monkeypatch.setattr(ui_mod, "rust_module", lambda: _Rust())

    msaa_calls: list[int] = []

    def fake_msaa(hwnd: int, deadline: float, out: list[Any]) -> None:
        msaa_calls.append(hwnd)
        out.append(("Button", "Fallback", (5, 6, 20, 10)))

    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", fake_msaa)
    uia_calls: list[int] = []
    monkeypatch.setattr(
        ui_mod,
        "_extract_uia_elements",
        lambda hwnd, *_a, **_k: uia_calls.append(hwnd),
    )

    # First call: slow Rust marks hwnd backed off for 60s and skips Python UIA.
    table = ui_mod.extract_ui_elements(1001, timeout_ms=50.0)
    assert rust_calls == [1001]
    assert msaa_calls == [1001]
    assert uia_calls == []
    assert table.get("#1").name == "Fallback"
    assert 1001 in ui_mod._uia_slow_until
    assert ui_mod._uia_slow_until[1001] == pytest.approx(1001.5 + 60.0)

    # Within backoff: both Rust and Python UIA are skipped; MSAA still runs.
    now["t"] = 1050.0
    slow_rust["slow"] = False
    table = ui_mod.extract_ui_elements(1001, timeout_ms=50.0)
    assert rust_calls == [1001]
    assert uia_calls == []
    assert msaa_calls == [1001, 1001]
    assert table.get("#1").name == "Fallback"

    # After expiry: UIA paths are attempted again and expired backoff is pruned.
    now["t"] = 1062.0
    ui_mod.extract_ui_elements(1001, timeout_ms=50.0)
    assert rust_calls == [1001, 1001]
    assert uia_calls == [1001]
    assert 1001 not in ui_mod._uia_slow_until


def test_slow_python_uia_marks_hwnd_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_uia_slow_until", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)

    now = {"t": 500.0}
    monkeypatch.setattr(ui_mod.time, "monotonic", lambda: now["t"])

    class _RustEmpty:
        def extract_ui_snapshot(self, hwnd: int, **kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(ui_mod, "rust_module", lambda: _RustEmpty())
    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", lambda *_a, **_k: None)

    def slow_python_uia(hwnd: int, *_a: Any, **_k: Any) -> None:
        now["t"] += 1.4

    monkeypatch.setattr(ui_mod, "_extract_uia_elements", slow_python_uia)

    ui_mod.extract_ui_elements(2002, timeout_ms=50.0)
    assert ui_mod._uia_slow_until[2002] == pytest.approx(501.4 + 60.0)


def test_probe_element_at_point_role_name_and_password_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_com_apartment", lambda: contextlib.nullcontext())
    monkeypatch.setattr(ui_mod, "_create_uia_client", lambda: ctypes.c_void_p(0x1000))
    monkeypatch.setattr(ui_mod, "_release_com", lambda _p: None)
    monkeypatch.setattr(ui_mod.ctypes, "WINFUNCTYPE", lambda *_a: (lambda fn: fn))

    state: dict[str, Any] = {
        "props": (False, 50000, "  Save\n", (0, 0, 10, 10)),
        "fail": False,
        "point": None,
    }

    def fake_elem_from_point(uia: Any, pt: Any, el_ref: Any) -> int:
        state["point"] = (pt.x, pt.y)
        if state["fail"]:
            return -1
        el_ref._obj.value = 0x2000
        return 0

    slots: list[Any] = [None] * 8
    slots[ui_mod._VT_UIA_ELEMENT_FROM_POINT] = fake_elem_from_point
    monkeypatch.setattr(ui_mod, "_vtable", lambda _ptr: slots)
    monkeypatch.setattr(ui_mod, "_read_element_props", lambda _el, _oa: state["props"])

    assert ui_mod.probe_element_at_point(12, 34) == ("Button", "Save", False)
    assert state["point"] == (12, 34)

    # Password fields never expose their name, even if a caller supplied one.
    state["props"] = (True, 50004, "hunter2", None)
    assert ui_mod.probe_element_at_point(1, 2) == ("Edit", "", True)

    # Element lookup failure -> None cleanly.
    state["fail"] = True
    assert ui_mod.probe_element_at_point(1, 2) is None

    # COM/init error -> None cleanly.
    def boom() -> Any:
        raise RuntimeError("com unavailable")

    monkeypatch.setattr(ui_mod, "_create_uia_client", boom)
    assert ui_mod.probe_element_at_point(1, 2) is None


def test_probe_element_at_point_fails_closed_when_is_password_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_com_apartment", lambda: contextlib.nullcontext())
    monkeypatch.setattr(ui_mod, "_create_uia_client", lambda: ctypes.c_void_p(0x1000))
    monkeypatch.setattr(ui_mod, "_release_com", lambda _p: None)
    monkeypatch.setattr(ui_mod.ctypes, "WINFUNCTYPE", lambda *_a: (lambda fn: fn))

    name_reads: list[int] = []

    def fake_elem_from_point(uia: Any, pt: Any, el_ref: Any) -> int:
        el_ref._obj.value = 0x2000
        return 0

    def fail_get_name(item: Any, bstr_ref: Any) -> int:
        name_reads.append(1)
        return 0

    def fail_get_ct(item: Any, ct_ref: Any) -> int:
        name_reads.append(1)
        return 0

    def fail_get_rect(item: Any, rect_ref: Any) -> int:
        return 1

    def raise_pw(item: Any, pw_ref: Any) -> int:
        raise RuntimeError("is_password failed")

    for get_pw in (lambda item, pw_ref: -2147467259, raise_pw):
        slots: list[Any] = [None] * 44
        slots[ui_mod._VT_UIA_ELEMENT_FROM_POINT] = fake_elem_from_point
        slots[ui_mod._VT_EL_CURRENT_CONTROL_TYPE] = fail_get_ct
        slots[ui_mod._VT_EL_CURRENT_NAME] = fail_get_name
        slots[ui_mod._VT_EL_CURRENT_BOUNDING_RECT] = fail_get_rect
        slots[ui_mod._VT_EL_CURRENT_IS_PASSWORD] = get_pw
        monkeypatch.setattr(ui_mod, "_vtable", lambda _ptr, s=slots: s)
        name_reads.clear()
        assert ui_mod.probe_element_at_point(5, 6) == ("Control", "", True)
        assert name_reads == []
