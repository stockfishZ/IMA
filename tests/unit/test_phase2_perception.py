"""Phase 2 map-first perception layer: Rust fast paths, window z-order, OCR, tight refine."""

from __future__ import annotations

import io
import sys
import types
from typing import Any

import pytest
from PIL import Image

import ima.controller.grounding_mixin as gm_mod
import ima.vision.capture as capture_mod
import ima.vision.ui_elements as ui_mod
from ima.controller.grounding_mixin import GroundingMixin
from ima.models import WindowInfo
from ima.vision.capture import list_windows_zorder, nudge_accessibility, ocr_image_bytes
from ima.vision.grounding_refine import refine_gui_target
from ima.vision.ui_elements import UIElement, UIElementTable, build_element_table


# ------------------------------------------------------- UIElement / table ---


def test_ui_element_trailing_defaults_and_prompt_state_formatting() -> None:
    base = UIElement(id="#1", role="Button", name="Save", rect=(10, 20, 30, 40))
    assert (base.is_static, base.focused, base.compact_rect, base.source) == (False, False, None, "uia")

    table = build_element_table([("Button", "Save", (10, 20, 30, 40))])
    assert table.source == "uia"
    assert table.format_for_prompt() == "#1 [Button] Save"
    assert "*" not in table.format_for_prompt(include_state=True)

    el = UIElement(
        id="#1",
        role="Button",
        name="Save",
        rect=(10, 20, 30, 40),
        is_static=True,
        focused=True,
        compact_rect=(1, 2, 3, 4),
        source="rust_uia",
    )
    rich = UIElementTable([el], source="rust_uia")
    assert rich.source == "rust_uia"
    line = rich.format_for_prompt(include_state=True)
    assert "*" in line and "[txt]" in line
    line_coords = rich.format_for_prompt(include_state=True, include_coords=True)
    assert "@(2,4)" in line_coords
    assert rich.format_for_prompt(include_state=False) == "#1 [Button] Save"


# ------------------------------------------------- Rust extract + fallback ---


class _RustWithSnapshot:
    def __init__(self, *, boom: bool = False) -> None:
        self.calls: list[tuple[int, dict[str, Any]]] = []
        self.boom = boom

    def extract_ui_snapshot(self, hwnd: int, **kwargs: Any) -> list[Any]:
        self.calls.append((hwnd, kwargs))
        if self.boom:
            raise RuntimeError("rust snapshot failed")
        return [
            ("Button", "Save", 10, 20, 50, 60, False, True, "uia"),
            {
                "role": "Text",
                "name": "Static Label",
                "left": 100,
                "top": 30,
                "right": 200,
                "bottom": 50,
                "is_static": True,
                "focused": False,
                "source": "uia",
            },
            ("Button", "Save", 10, 20, 50, 60, False, False, "uia"),
        ]


def test_extract_ui_elements_uses_rust_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)
    fake = _RustWithSnapshot()
    monkeypatch.setattr(ui_mod, "rust_module", lambda: fake)

    table = ui_mod.extract_ui_elements(
        4242, max_elements=5, timeout_ms=50.0, include_static_text=True
    )
    assert table.source == "rust_uia"
    assert len(table) == 2
    assert fake.calls == [
        (
            4242,
            {
                "max_visited": 2000,
                "max_items": 37,
                "timeout_ms": 50.0,
                "include_static_text": True,
            },
        )
    ]
    first, second = table.elements
    assert (first.id, first.role, first.name, first.rect) == ("#1", "Button", "Save", (10, 20, 40, 40))
    assert first.focused is True and first.is_static is False and first.source == "uia"
    assert (second.role, second.name, second.rect) == ("Text", "Static Label", (100, 30, 100, 20))
    assert second.is_static is True and second.source == "uia"


def test_extract_ui_elements_falls_back_on_rust_error_or_missing_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)
    fallback_calls: list[int] = []

    def fake_msaa(hwnd: int, deadline: float, out: list[Any]) -> None:
        fallback_calls.append(hwnd)
        out.append(("Button", "Fallback", (5, 6, 20, 10)))

    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", fake_msaa)
    monkeypatch.setattr(ui_mod, "_extract_uia_elements", lambda *_a, **_k: None)

    for rust in (_RustWithSnapshot(boom=True), object()):
        fallback_calls.clear()
        monkeypatch.setattr(ui_mod, "rust_module", lambda r=rust: r)
        table = ui_mod.extract_ui_elements(777, timeout_ms=100.0)
        assert fallback_calls == [777]
        assert table.source == "uia"
        assert len(table) == 1 and table.get("#1").name == "Fallback"


def test_extract_ui_elements_empty_rust_snapshot_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)

    class _EmptyRust:
        def extract_ui_snapshot(self, hwnd: int, **kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(ui_mod, "rust_module", lambda: _EmptyRust())
    fallback_calls: list[int] = []

    def fake_msaa(hwnd: int, deadline: float, out: list[Any]) -> None:
        fallback_calls.append(hwnd)
        out.append(("Button", "Fallback", (5, 6, 20, 10)))

    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", fake_msaa)
    monkeypatch.setattr(ui_mod, "_extract_uia_elements", lambda *_a, **_k: None)

    table = ui_mod.extract_ui_elements(999, timeout_ms=50.0)
    assert fallback_calls == [999]
    assert table.source == "uia"
    assert len(table) == 1 and table.get("#1").name == "Fallback"


def test_extract_ui_elements_rust_overfetches_before_window_rect_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)
    calls: list[int] = []

    class _OverfetchRust:
        def extract_ui_snapshot(self, hwnd: int, **kwargs: Any) -> list[Any]:
            calls.append(int(kwargs["max_items"]))
            return [
                ("Button", "Outside", 500, 500, 560, 560, False, False, "rust_uia"),
                ("Button", "Inside", 20, 20, 60, 60, False, False, "rust_uia"),
            ]

    monkeypatch.setattr(ui_mod, "rust_module", lambda: _OverfetchRust())
    table = ui_mod.extract_ui_elements(
        555, window_rect=(0, 0, 100, 100), max_elements=2, timeout_ms=50.0
    )
    assert calls == [34]
    assert [el.name for el in table.elements] == ["Inside"]


def test_nudge_last_prunes_and_backs_off_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: True)
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    now = {"t": 1000.0}
    monkeypatch.setattr(ui_mod.time, "monotonic", lambda: now["t"])
    attempts: list[int] = []
    results = {"ok": False, "next": 3000.0}

    def fake_nudge(hwnd: int, *, timeout_ms: int = 100) -> bool:
        attempts.append(hwnd)
        return bool(results["ok"])

    monkeypatch.setattr(capture_mod, "nudge_accessibility", fake_nudge)

    ui_mod._maybe_nudge_accessibility(11)
    assert attempts == [11]
    now["t"] = 1004.0
    ui_mod._maybe_nudge_accessibility(11)
    assert attempts == [11]  # still in 5s failure backoff
    now["t"] = 1006.0
    results["ok"] = True
    ui_mod._maybe_nudge_accessibility(11)
    assert attempts == [11, 11]  # retried after 5s
    now["t"] = 1030.0
    ui_mod._maybe_nudge_accessibility(11)
    assert attempts == [11, 11]  # full 60s cooldown after success

    # Cap eviction: fill to 256 with fresh entries, then adding a new hwnd evicts oldest.
    ui_mod._nudge_last.clear()
    now["t"] = results["next"]
    for i in range(256):
        ui_mod._nudge_last[1000 + i] = now["t"] - (255 - i) * 0.1
    ui_mod._maybe_nudge_accessibility(5000)
    assert len(ui_mod._nudge_last) == 256
    assert 1000 not in ui_mod._nudge_last  # oldest evicted

    # Expired entries are pruned before capacity check.
    ui_mod._nudge_last.clear()
    ui_mod._nudge_last[1] = now["t"] - 61.0
    ui_mod._maybe_nudge_accessibility(2)
    assert 1 not in ui_mod._nudge_last and 2 in ui_mod._nudge_last


def test_extract_ui_elements_nudges_chromium_once_per_hwnd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: True)
    nudges: list[int] = []
    monkeypatch.setattr(capture_mod, "nudge_accessibility", lambda hwnd: nudges.append(hwnd) or False)
    monkeypatch.setattr(ui_mod, "rust_module", lambda: _RustWithSnapshot())

    ui_mod.extract_ui_elements(123)
    ui_mod.extract_ui_elements(123)
    assert nudges == [123]
    ui_mod.extract_ui_elements(456)
    assert nudges == [123, 456]


# ------------------------------------------- capture: list/nudge/ocr hooks ---


class _RustWindows:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def list_windows_zorder(self, *, max_windows: int = 32) -> list[Any]:
        self.calls.append(max_windows)
        return [
            (101, "chrome.exe", "Alpha", (0, 0, 100, 100)),
            (102, "notepad.exe", "Beta", 10, 20, 110, 220),
            (101, "chrome.exe", "Dup", (0, 0, 100, 100)),
            {"hwnd": 103, "process_name": "Code.exe", "title": "Gamma", "rect": [1, 2, 3, 4]},
        ]


def test_list_windows_zorder_delegates_to_rust(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _RustWindows()
    monkeypatch.setattr(capture_mod, "rust_module", lambda: fake)
    out = list_windows_zorder(max_windows=2)
    assert fake.calls == [2]
    assert [w.hwnd for w in out] == [101, 102]
    assert out[0] == WindowInfo(hwnd=101, process_name="chrome.exe", title="Alpha", rect=(0, 0, 100, 100))
    assert out[1].rect == (10, 20, 110, 220)


def test_list_windows_zorder_pure_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture_mod, "rust_module", lambda: None)
    monkeypatch.setattr(capture_mod.sys, "platform", "win32")

    fake_gui = types.ModuleType("win32gui")
    fake_gui.GetTopWindow = lambda _hwnd: 10
    fake_gui.GetWindow = lambda hwnd, cmd: {10: 20, 20: 30, 30: 0}.get(hwnd, 0)
    fake_gui.IsWindowVisible = lambda hwnd: True
    fake_gui.IsIconic = lambda hwnd: False
    fake_proc = types.ModuleType("win32process")
    fake_proc.GetWindowThreadProcessId = lambda hwnd: (1, {10: 111, 20: 222, 30: 333}[hwnd])
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setitem(sys.modules, "win32process", fake_proc)
    monkeypatch.setattr(capture_mod, "_is_window_cloaked", lambda hwnd: hwnd == 20)
    monkeypatch.setattr(
        capture_mod,
        "window_info_from_hwnd",
        lambda hwnd: WindowInfo(
            hwnd=hwnd, process_name=f"app{hwnd}.exe", title=f"Win{hwnd}", rect=(0, 0, 50, 50)
        ),
    )

    out = list_windows_zorder(max_windows=10)
    assert [w.hwnd for w in out] == [10, 30]
    assert [w.hwnd for w in list_windows_zorder(max_windows=1)] == [10]


def test_nudge_accessibility_rust_and_pure_python(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    class _RustNudge:
        def nudge_accessibility(self, hwnd: int, *, timeout_ms: int = 100) -> bool:
            calls.append((hwnd, timeout_ms))
            return True

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _RustNudge())
    assert nudge_accessibility(0) is False
    assert nudge_accessibility(-5) is False
    assert nudge_accessibility(123, timeout_ms=55) is True
    assert calls == [(123, 55)]

    monkeypatch.setattr(capture_mod, "rust_module", lambda: None)
    monkeypatch.setattr(capture_mod.sys, "platform", "win32")
    real_ctypes = capture_mod.ctypes
    sent: list[tuple[Any, ...]] = []
    state = {"ret": 1}

    class _FakeUser32:
        def SendMessageTimeoutW(self, *args: Any) -> int:
            sent.append(args)
            return state["ret"]

    class _FakeCtypes:
        c_size_t = real_ctypes.c_size_t
        c_void_p = real_ctypes.c_void_p
        c_uint = real_ctypes.c_uint
        c_ssize_t = real_ctypes.c_ssize_t
        byref = staticmethod(real_ctypes.byref)
        windll = types.SimpleNamespace(user32=_FakeUser32())

    monkeypatch.setattr(capture_mod, "ctypes", _FakeCtypes())
    assert nudge_accessibility(321, timeout_ms=42) is True
    assert len(sent) == 1
    args = sent[0]
    assert args[0].value == 321
    assert args[1].value == 0x003D
    assert args[3].value == -4
    assert args[4].value == 0x0002
    assert args[5].value == 42
    assert nudge_accessibility(321, timeout_ms=0) is True
    assert sent[-1][5].value == 10  # 0 would wait forever in SendMessageTimeoutW
    state["ret"] = 0
    assert nudge_accessibility(321) is False


def test_ocr_image_bytes_rust_delegation_and_empty_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (2, 1), (255, 0, 0)).save(buf, "PNG")
    png = buf.getvalue()

    monkeypatch.setattr(capture_mod, "rust_module", lambda: None)
    assert ocr_image_bytes(png) == ""
    assert ocr_image_bytes(b"") == ""

    seen: list[tuple[bytes, int, int]] = []

    class _RustOcr:
        def ocr_image_bgra(self, data: bytes, width: int, height: int) -> str:
            seen.append((bytes(data), width, height))
            return "recognized"

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _RustOcr())
    assert ocr_image_bytes(png) == "recognized"
    data, width, height = seen[0]
    assert (width, height) == (2, 1)
    assert data == b"\x00\x00\xff\xff\x00\x00\xff\xff"

    class _BoomOcr:
        def ocr_image_bgra(self, *_a: Any) -> str:
            raise RuntimeError("no ocr")

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _BoomOcr())
    assert ocr_image_bytes(png) == ""


# ---------------------------------------------- tight-only refine behavior ---


async def test_refine_gui_target_tight_only_stops_after_one_crop() -> None:
    img = Image.new("RGB", (1920, 1020), color=(240, 240, 240))
    raw_args = {"point_2d": [400, 350], "label": "C1"}

    async def _run(**kwargs: Any) -> tuple[dict[str, Any], Any, int]:
        calls = 0

        async def null_model(_messages: Any) -> str:
            nonlocal calls
            calls += 1
            return '{"box_2d": null}'

        updated, outcome = await refine_gui_target(
            "right_click", raw_args, img, null_model, timeout=5.0, **kwargs
        )
        return updated, outcome, calls

    updated, outcome, calls = await _run(tight_only=True)
    assert calls == 1
    assert updated is raw_args
    assert outcome is None

    updated, outcome, calls = await _run()
    assert calls == 3
    assert updated is raw_args
    assert outcome is not None and outcome.not_found is True
    assert outcome.full_window_attempted is True


# ---------------------------------------- grounding mixin source dispatch ---


async def test_maybe_refine_gui_proposal_detailed_source_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_refine(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], None]:
        calls.append((args, kwargs))
        return args[1], None

    monkeypatch.setattr(gm_mod, "refine_gui_target", fake_refine)

    async def _model_call(_messages: Any) -> str:
        return ""

    dummy = types.SimpleNamespace(
        settings=types.SimpleNamespace(guide_refine_enabled=True, guide_refine_timeout_s=2.0),
        gateway_client=object(),
        _refine_model_call=_model_call,
        _resolve_inspect_crop=lambda _cid=None: None,
    )
    dummy._lookup_cached_refined_target = lambda _cap, _label, _ctx: None  # type: ignore[attr-defined]
    raw_args = {"point_2d": [400, 350], "label": "Save"}
    raw_ev = {"arguments": raw_args}
    prop = types.SimpleNamespace(action_type=types.SimpleNamespace(value="right_click"), payload="")
    cap = types.SimpleNamespace(native_image=object())

    for source in ("uia", "rust_uia", "ocr"):
        got_prop, got_outcome = await GroundingMixin._maybe_refine_gui_proposal_detailed(
            dummy, raw_ev, prop, cap, grounding_source=source
        )
        assert got_prop is prop and got_outcome is None
    assert calls == []

    got_prop, got_outcome = await GroundingMixin._maybe_refine_gui_proposal_detailed(
        dummy, raw_ev, prop, cap, grounding_source="pixel"
    )
    assert got_prop is prop and got_outcome is None
    assert len(calls) == 1
    assert calls[0][1].get("tight_only") is True
    assert calls[0][0][1] is raw_args

    await GroundingMixin._maybe_refine_gui_proposal_detailed(dummy, raw_ev, prop, cap)
    assert len(calls) == 2
    assert "tight_only" not in calls[1][1]
