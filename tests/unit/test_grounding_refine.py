"""Unit and controller tests for Guide Mode code-side grounding refinement."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gemini_client import GeminiClient, _thinking_config_for_model
from ima.config import ImaSettings, save_settings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import WindowInfo
from ima.ui.guide_grammar import ANNOTATE_SCREEN_TOOL_SCHEMA
from ima.vision.capture import ScreenCapturer
from ima.vision.grounding_refine import (
    DEFAULT_CROP_SCALE,
    DEFAULT_MIN_CROP_FRAC,
    RETRY_CROP_SCALE,
    RETRY_MIN_CROP_FRAC,
    apply_zoom_relative_payload,
    box_around_point,
    compute_refine_crop,
    crop_box_to_window_box,
    encode_crop,
    map_zoom_relative_items,
    normalize_box_2d,
    parse_refine_response,
    refine_annotation_payload,
    refine_box,
)
from ima.vision.privacy_guard import PrivacyGuard

FAKE_GEMINI_KEY = "AIzaSyTestGroundingRefineKey1234567890"


# ------------------------------------------------------- pure geometry / parse ---


def test_normalize_box_2d_and_box_around_point() -> None:
    assert normalize_box_2d([200, 300, 100, 150]) == (100.0, 150.0, 200.0, 300.0)
    assert normalize_box_2d([-20, 50, 1050, 120]) == (0.0, 50.0, 1000.0, 120.0)
    assert normalize_box_2d([100, 100, 100.5, 200]) is None
    assert normalize_box_2d([True, 10, 20, 30]) is None
    assert normalize_box_2d([10, 20, 30]) is None
    assert normalize_box_2d([float("nan"), 10, 20, 30]) is None

    assert box_around_point([500, 400], half=20.0) == (480.0, 380.0, 520.0, 420.0)
    assert box_around_point([5, 995], half=20.0) == (0.0, 975.0, 25.0, 1000.0)
    assert box_around_point([100]) is None
    assert box_around_point([False, 100]) is None


def test_compute_refine_crop_scale_min_frac_edges_and_nonsquare() -> None:
    # Small box in 1920x1080 hits DEFAULT_MIN_CROP_FRAC=0.20 of min(1920, 1080) = 216 px
    crop = compute_refine_crop((495, 495, 505, 505), (1920, 1080))
    x0, y0, x1, y1 = crop
    assert DEFAULT_MIN_CROP_FRAC == 0.20
    assert (x1 - x0) >= 216
    assert (y1 - y0) >= 216
    assert 0 <= x0 < x1 <= 1920
    assert 0 <= y0 < y1 <= 1080

    # Large box uses 3x expansion
    big = compute_refine_crop((400, 300, 500, 450), (1000, 1000), scale=3.0, min_frac=0.14)
    assert big == (150, 300, 600, 600)

    # Edge box shifts inward instead of shrinking below min_side
    edge = compute_refine_crop((0, 0, 20, 20), (1000, 800), scale=3.0, min_frac=0.14)
    assert edge[0] == 0 and edge[1] == 0
    assert edge[2] >= 112 and edge[3] >= 112

    right_edge = compute_refine_crop((980, 980, 1000, 1000), (1000, 800), scale=3.0, min_frac=0.14)
    assert right_edge[2] == 1000 and right_edge[3] == 800
    assert (right_edge[2] - right_edge[0]) >= 112
    assert (right_edge[3] - right_edge[1]) >= 112


def test_crop_box_to_window_box_roundtrip_ltspice_r1() -> None:
    # Simulate 1920x1080 LTspice capture where model initially boxed label "R1" slightly above/left of resistor body
    image_size = (1920, 1080)
    label_box = (410.0, 385.0, 435.0, 415.0)
    true_symbol = (445.0, 410.0, 475.0, 470.0)

    crop_rect = compute_refine_crop(label_box, image_size, scale=3.0, min_frac=0.14)
    x0, y0, x1, y1 = crop_rect
    cw, ch = x1 - x0, y1 - y0

    # Express true_symbol in crop-relative 0-1000 coordinates
    sym_py0 = true_symbol[0] / 1000.0 * image_size[1]
    sym_px0 = true_symbol[1] / 1000.0 * image_size[0]
    sym_py1 = true_symbol[2] / 1000.0 * image_size[1]
    sym_px1 = true_symbol[3] / 1000.0 * image_size[0]
    crop_box = (
        (sym_py0 - y0) / ch * 1000.0,
        (sym_px0 - x0) / cw * 1000.0,
        (sym_py1 - y0) / ch * 1000.0,
        (sym_px1 - x0) / cw * 1000.0,
    )

    mapped = crop_box_to_window_box(crop_box, crop_rect, image_size)
    for got, exp in zip(mapped, true_symbol):
        assert abs(got - exp) < 1e-6

    # Clamping out-of-range crop box
    clamped = crop_box_to_window_box((-50.0, -50.0, 1200.0, 1200.0), (0, 0, 1920, 1080), image_size)
    assert clamped == (0.0, 0.0, 1000.0, 1000.0)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"box_2d": [100, 200, 300, 400]}', (100.0, 200.0, 300.0, 400.0)),
        ('```json\n{"box_2d": [10, 20, 50, 80]}\n```', (10.0, 20.0, 50.0, 80.0)),
        ('Here is the target: {"box_2d": [120, 220, 180, 320]} (note: {extra})', (120.0, 220.0, 180.0, 320.0)),
        ('{"box_2d": null} ignore {this} [10, 20, 30, 40]', None),
        ('{"other": [10, 20, 30, 40]}', None),
        ("[100, 200, 300, 400]", (100.0, 200.0, 300.0, 400.0)),
        ('{"box_2d": null}', None),
        ("not json at all", None),
        ("", None),
        ('{"box_2d": [-20, 10, 50, 60]}', None),
        ('{"box_2d": [10, 10, 1010, 50]}', None),
        ('{"box_2d": [100, 200, 101, 250]}', None),  # tiny (<2)
        ('{"box_2d": [10, 10, 990, 990]}', None),  # nearly full crop
    ],
)
def test_parse_refine_response_variants(text: str, expected: tuple[float, float, float, float] | None) -> None:
    assert parse_refine_response(text) == expected


def test_encode_crop_returns_data_uri() -> None:
    img = Image.new("RGB", (800, 600), color=(40, 80, 120))
    uri = encode_crop(img, (100, 100, 250, 220), max_edge=1024)
    assert uri.startswith("data:image/") and ";base64," in uri


# --------------------------------------------------------- zoom_relative ---


def test_map_zoom_relative_items_and_payload() -> None:
    crop_rect = (400, 200, 800, 600)
    image_size = (1000, 1000)

    items = [
        {"type": "box", "zoom_relative": True, "box_2d": [250, 500, 750, 1000], "label": "R1"},
        {"type": "point", "zoom_relative": True, "point_2d": [500, 500], "label": "pin"},
        {"type": "arrow", "zoom_relative": True, "x1": 0, "y1": 0, "x2": 1000, "y2": 1000},
        {"type": "box", "box_2d": [10, 20, 30, 40]},
    ]
    mapped = map_zoom_relative_items(items, crop_rect, image_size)
    assert "zoom_relative" not in mapped[0]
    assert mapped[0]["box_2d"] == [300, 600, 500, 800]
    assert mapped[1]["point_2d"] == [400, 600]
    assert mapped[2]["x1"] == 400.0 and mapped[2]["y1"] == 200.0
    assert mapped[2]["x2"] == 800.0 and mapped[2]["y2"] == 600.0
    assert mapped[3]["box_2d"] == [10, 20, 30, 40]

    # Missing crop rect safely strips flag and leaves coords unchanged
    payload = json.dumps({"annotations": [{"type": "box", "zoom_relative": True, "box_2d": [100, 200, 300, 400]}]})
    unchanged_coords = json.loads(apply_zoom_relative_payload(payload, None, None))
    assert "zoom_relative" not in unchanged_coords["annotations"][0]
    assert unchanged_coords["annotations"][0]["box_2d"] == [100, 200, 300, 400]


# --------------------------------------------------- async refine helpers ---


async def test_refine_box_and_payload_corrects_r1_and_handles_failures() -> None:
    img = Image.new("RGB", (1920, 1080), color=(245, 245, 245))
    orig_label_box = (410.0, 385.0, 435.0, 415.0)
    crop_rect = compute_refine_crop(orig_label_box, img.size)
    x0, y0, x1, y1 = crop_rect

    # True resistor symbol adjacent to the label box, inside the refine crop
    target_sym = (440.0, 405.0, 468.0, 435.0)
    crop_sym = (
        round((target_sym[0] / 1000.0 * 1080 - y0) / (y1 - y0) * 1000.0),
        round((target_sym[1] / 1000.0 * 1920 - x0) / (x1 - x0) * 1000.0),
        round((target_sym[2] / 1000.0 * 1080 - y0) / (y1 - y0) * 1000.0),
        round((target_sym[3] / 1000.0 * 1920 - x0) / (x1 - x0) * 1000.0),
    )

    async def good_model(_msgs: list[dict[str, Any]]) -> str:
        return json.dumps({"box_2d": list(crop_sym)})

    refined = await refine_box(img, orig_label_box, "R1", good_model, timeout=2.0, context="Where is R1?")
    assert refined is not None
    for got, exp in zip(refined, target_sym):
        assert abs(got - exp) < 2.0

    # Failure modes keep None
    async def null_model(_msgs: list[dict[str, Any]]) -> str:
        return '{"box_2d": null}'

    async def garbage_model(_msgs: list[dict[str, Any]]) -> str:
        return "sorry cannot help"

    async def boom_model(_msgs: list[dict[str, Any]]) -> str:
        raise RuntimeError("boom")

    async def slow_model(_msgs: list[dict[str, Any]]) -> str:
        await asyncio.sleep(5.0)
        return json.dumps({"box_2d": list(crop_sym)})

    assert await refine_box(img, orig_label_box, "R1", null_model, timeout=1.0) is None
    assert await refine_box(img, orig_label_box, "R1", garbage_model, timeout=1.0) is None
    assert await refine_box(img, orig_label_box, "R1", boom_model, timeout=1.0) is None
    assert await refine_box(img, orig_label_box, "R1", slow_model, timeout=0.12) is None

    # Payload: element_id skipped, zoom_relative skipped, point_2d refined to center, max_refines respected
    calls = 0

    async def counting_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        return json.dumps({"box_2d": [400, 400, 600, 600]})

    payload = json.dumps(
        {
            "annotations": [
                {"type": "box", "element_id": "#24", "label": "Component"},
                {"type": "box", "zoom_relative": True, "box_2d": [100, 100, 200, 200], "label": "Zoomed"},
                {"type": "box", "box_2d": [410, 385, 435, 415], "label": "R1"},
                {"type": "point", "point_2d": [500, 500], "label": "Center"},
                {"type": "box", "box_2d": [100, 100, 150, 150], "label": "C1"},
                {"type": "box", "box_2d": [700, 700, 750, 750], "label": "L1"},
            ]
        }
    )
    new_payload, outcomes = await refine_annotation_payload(
        payload,
        img,
        counting_model,
        timeout=3.0,
        max_refines=2,
    )
    assert calls == 2
    assert len(outcomes) == 2
    parsed = json.loads(new_payload)["annotations"]
    assert parsed[0]["element_id"] == "#24"
    assert parsed[1]["zoom_relative"] is True
    assert parsed[2]["box_2d"] != [410, 385, 435, 415]
    # point_2d at index 3 was refined to center of mapped box
    assert isinstance(parsed[3]["point_2d"], list) and len(parsed[3]["point_2d"]) == 2
    # C1 and L1 untouched due to max_refines=2
    assert parsed[4]["box_2d"] == [100, 100, 150, 150]
    assert parsed[5]["box_2d"] == [700, 700, 750, 750]

    # Top-level coordinate_space="pixels" skips norm1000 refine
    px_calls = 0

    async def px_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal px_calls
        px_calls += 1
        return '{"box_2d": [100, 100, 200, 200]}'

    px_payload = json.dumps(
        {"coordinate_space": "pixels", "annotations": [{"type": "box", "box_2d": [10, 20, 100, 200]}]}
    )
    out_px, out_px_outcomes = await refine_annotation_payload(px_payload, img, px_model, timeout=1.0)
    assert px_calls == 0
    assert out_px == px_payload
    assert out_px_outcomes == []


async def test_refine_box_retries_wide_on_explicit_null_234338_r1(caplog) -> None:
    # Exact 23:43:38 LTspice R1 scenario on 1280x680
    img = Image.new("RGB", (1280, 680), color=(245, 245, 245))
    orig_box = (472.0, 831.0, 586.0, 857.0)
    target_r1 = (390.0, 891.0, 450.0, 906.0)

    tight_crop = compute_refine_crop(orig_box, img.size, scale=DEFAULT_CROP_SCALE, min_frac=DEFAULT_MIN_CROP_FRAC)
    wide_crop = compute_refine_crop(orig_box, img.size, scale=RETRY_CROP_SCALE, min_frac=RETRY_MIN_CROP_FRAC)
    assert wide_crop[2] > tight_crop[2]
    # R1 right edge (906/1000*1280 = 1159.68) is clipped by tight_crop but contained inside wide_crop
    r1_px_x0 = target_r1[1] / 1000.0 * img.size[0]
    r1_px_x1 = target_r1[3] / 1000.0 * img.size[0]
    assert tight_crop[2] < r1_px_x1
    assert wide_crop[0] <= r1_px_x0 and wide_crop[2] >= r1_px_x1

    wx0, wy0, wx1, wy1 = wide_crop
    crop_r1 = (
        round((target_r1[0] / 1000.0 * img.size[1] - wy0) / (wy1 - wy0) * 1000.0),
        round((target_r1[1] / 1000.0 * img.size[0] - wx0) / (wx1 - wx0) * 1000.0),
        round((target_r1[2] / 1000.0 * img.size[1] - wy0) / (wy1 - wy0) * 1000.0),
        round((target_r1[3] / 1000.0 * img.size[0] - wx0) / (wx1 - wx0) * 1000.0),
    )

    calls = 0

    async def two_pass_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return '{"box_2d": null}'
        return json.dumps({"box_2d": list(crop_r1)})

    payload = json.dumps({"annotations": [{"type": "box", "box_2d": list(orig_box), "label": "R1"}]})
    with caplog.at_level("INFO", logger="ima.vision.grounding_refine"):
        new_payload, outcomes = await refine_annotation_payload(payload, img, two_pass_model, timeout=3.0)

    assert calls == 2
    assert len(outcomes) == 1
    assert outcomes[0].retried_wide is True
    assert outcomes[0].crop_rect == wide_crop
    for got, exp in zip(outcomes[0].refined, target_r1):
        assert abs(got - exp) < 2.0
    updated_box = json.loads(new_payload)["annotations"][0]["box_2d"]
    assert updated_box != [round(v) for v in orig_box]
    assert any("retrying wide" in rec.message for rec in caplog.records)
    assert any("hit (wide)" in rec.message for rec in caplog.records)


async def test_refine_box_no_wide_retry_on_error_garbage_timeout_or_low_budget() -> None:
    img = Image.new("RGB", (1280, 680), color=(245, 245, 245))
    orig_box = (472.0, 831.0, 586.0, 857.0)

    for reply in ("sorry cannot help", '{"other": [10, 20, 30, 40]}', '{"box_2d": [-20, 10, 50, 60]}'):
        calls = 0

        async def bad_model(_msgs: list[dict[str, Any]], r: str = reply) -> str:
            nonlocal calls
            calls += 1
            return r

        assert await refine_box(img, orig_box, "R1", bad_model, timeout=2.0) is None
        assert calls == 1

    calls = 0

    async def boom_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("network error")

    assert await refine_box(img, orig_box, "R1", boom_model, timeout=2.0) is None
    assert calls == 1

    calls = 0

    async def slow_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(2.0)
        return '{"box_2d": null}'

    assert await refine_box(img, orig_box, "R1", slow_model, timeout=0.12) is None
    assert calls == 1

    calls = 0

    async def null_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        return '{"box_2d": null}'

    # Budget <= 0.3s remaining after tight null skips the wide retry
    assert await refine_box(img, orig_box, "R1", null_model, timeout=0.25) is None
    assert calls == 1


async def test_refine_box_no_wide_retry_when_tight_crop_already_full_image() -> None:
    img = Image.new("RGB", (400, 400), color=(245, 245, 245))
    large_box = (200.0, 200.0, 800.0, 800.0)
    assert compute_refine_crop(large_box, img.size) == (0, 0, 400, 400)

    calls = 0

    async def null_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        return '{"box_2d": null}'

    assert await refine_box(img, large_box, "Window", null_model, timeout=2.0) is None
    assert calls == 1


async def test_refine_box_both_tight_and_wide_null_keeps_original() -> None:
    img = Image.new("RGB", (1280, 680), color=(245, 245, 245))
    orig_box = [472, 831, 586, 857]
    calls = 0

    async def null_model(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        return '{"box_2d": null}'

    payload = json.dumps({"annotations": [{"type": "box", "box_2d": orig_box, "label": "R1"}]})
    new_payload, outcomes = await refine_annotation_payload(payload, img, null_model, timeout=2.0)
    assert calls == 2
    assert outcomes == []
    assert new_payload == payload


# ----------------------------------------- GeminiClient per-call overrides ---


def test_thinking_config_override_supports_gemini25_and_gemini3() -> None:
    assert _thinking_config_for_model("gemini-3.5-flash-lite") == {"thinkingLevel": "minimal"}
    assert _thinking_config_for_model("gemini-3.5-flash-lite", thinking_level="low") == {"thinkingLevel": "low"}
    assert _thinking_config_for_model("gemini-2.5-flash") == {"thinkingBudget": 0}
    assert _thinking_config_for_model("gemini-2.5-flash", thinking_level="low") == {"thinkingBudget": 512}
    assert _thinking_config_for_model("gemini-2.0-flash", thinking_level="low") is None


def test_annotate_screen_schema_includes_zoom_relative_and_symbol_guidance() -> None:
    desc = ANNOTATE_SCREEN_TOOL_SCHEMA["function"]["description"].lower()
    props = ANNOTATE_SCREEN_TOOL_SCHEMA["function"]["parameters"]["properties"]["annotations"]["items"]["properties"]
    assert "symbol" in desc or "zig-zag" in desc
    assert "zoom_relative" in props
    assert props["zoom_relative"]["type"] == "boolean"
    assert "symbol" in props["box_2d"]["description"].lower()


# ----------------------------------------------------- controller e2e hooks ---


class _FakeTTSBackend:
    name = "fake-tts"

    def speak(self, text: str, stop_event: threading.Event) -> None:
        pass

    def stop(self) -> None:
        pass


class _NoopHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class _FakeRecorder(AudioRecorder):
    def __init__(self) -> None:
        super().__init__(sample_rate=16000)
        self._wav = pcm16_to_wav(b"\x01\x02" * 400, 16000)

    def record_until_silence(
        self,
        max_seconds: float = 12.0,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        return self._wav


def _make_controller(
    qtbot,
    tmp_path: Path,
    gemini_client: GeminiClient,
    *,
    refine_enabled: bool = True,
) -> ImaController:
    data_dir = tmp_path / "data"
    settings = ImaSettings(
        project_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "ima.db",
        screenshots_dir=data_dir / "screenshots",
        audit_jsonl_path=data_dir / "logs" / "audit.jsonl",
        backend_mode="gemini",
        guide_overlay_enabled=True,
        guide_refine_enabled=refine_enabled,
        guide_refine_timeout_s=5.0,
        wake_word_enabled=False,
        tts_enabled=False,
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
    )
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    win = WindowInfo(hwnd=777, process_name="XVIIx64.exe", title="RC.asc", rect=(0, 0, 1000, 1000))
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy)
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (1000, 1000), color=(250, 250, 250)),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=gemini_client,
        recorder=_FakeRecorder(),
        tts=LocalTTS(enabled=False, backends=[_FakeTTSBackend()]),
        wake_word=WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller


async def test_controller_refine_hook_updates_box_with_low_thinking(qtbot, tmp_path: Path) -> None:
    seen_bodies: list[dict[str, Any]] = []
    initial_box = [400, 400, 440, 440]
    crop_rect = compute_refine_crop((400.0, 400.0, 440.0, 440.0), (1000, 1000))
    # Return a shifted box [600, 600, 800, 800] inside the refine crop
    expected_win = crop_box_to_window_box((600.0, 600.0, 800.0, 800.0), crop_rect, (1000, 1000))

    def handler(req: httpx.Request) -> httpx.Response:
        if "streamGenerateContent" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "annotate_screen",
                                            "args": {
                                                "annotations": [
                                                    {"type": "box", "box_2d": initial_box, "label": "R1"}
                                                ]
                                            },
                                        },
                                        "thoughtSignature": "sig-r1",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            elif len(seen_bodies) == 2:
                # Refine request
                payload = {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": '{"box_2d": [600, 600, 800, 800]}'}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            else:
                payload = {
                    "candidates": [
                        {"content": {"parts": [{"text": "Highlighted R1."}]}, "finishReason": "STOP"}
                    ]
                }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(payload)}\n\n".encode("utf-8"),
            )
        return httpx.Response(404)

    gemini_client = GeminiClient(FAKE_GEMINI_KEY, transport=httpx.MockTransport(handler))
    controller = _make_controller(qtbot, tmp_path, gemini_client, refine_enabled=True)
    try:
        cap = controller.capturer.capture_foreground(save=False)
        reply = await controller.submit_prompt("Point at R1", capture=cap)
        assert reply is not None
        assert len(seen_bodies) == 3

        # Refine request used thinkingLevel=off and temperature=0.0 without tools (Tier 1 Item 3)
        refine_body = seen_bodies[1]
        assert refine_body["generationConfig"]["temperature"] == 0.0
        assert refine_body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "off"}
        assert "tools" not in refine_body

        anns = controller.guide_overlay.annotations
        assert len(anns) == 1
        assert abs(anns[0].y - round(expected_win[0])) <= 1.0
        assert abs(anns[0].x - round(expected_win[1])) <= 1.0
    finally:
        await controller.aclose()


async def test_controller_refine_disabled_skips_extra_call(qtbot, tmp_path: Path) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "streamGenerateContent" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "annotate_screen",
                                            "args": {
                                                "annotations": [
                                                    {"type": "box", "box_2d": [400, 400, 440, 440], "label": "R1"}
                                                ]
                                            },
                                        },
                                        "thoughtSignature": "sig-r1-off",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            else:
                payload = {
                    "candidates": [
                        {"content": {"parts": [{"text": "Done."}]}, "finishReason": "STOP"}
                    ]
                }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(payload)}\n\n".encode("utf-8"),
            )
        return httpx.Response(404)

    gemini_client = GeminiClient(FAKE_GEMINI_KEY, transport=httpx.MockTransport(handler))
    controller = _make_controller(qtbot, tmp_path, gemini_client, refine_enabled=False)
    try:
        cap = controller.capturer.capture_foreground(save=False)
        reply = await controller.submit_prompt("Point at R1", capture=cap)
        assert reply is not None
        assert len(seen_bodies) == 2
        anns = controller.guide_overlay.annotations
        assert len(anns) == 1
        assert abs(anns[0].y - 400.0) <= 1.0
        assert abs(anns[0].x - 400.0) <= 1.0
    finally:
        await controller.aclose()


async def test_controller_inspect_region_zoom_relative_maps_in_code_without_refine(
    qtbot,
    tmp_path: Path,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "streamGenerateContent" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "inspect_region",
                                            "args": {"box_2d": [200, 200, 600, 600], "reason": "Zoom on R1"},
                                        },
                                        "thoughtSignature": "sig-inspect",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            elif len(seen_bodies) == 2:
                payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "annotate_screen",
                                            "args": {
                                                "annotations": [
                                                    {
                                                        "type": "box",
                                                        "zoom_relative": True,
                                                        "box_2d": [250, 250, 750, 750],
                                                        "label": "R1",
                                                    }
                                                ]
                                            },
                                        },
                                        "thoughtSignature": "sig-ann-zoom",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            else:
                payload = {
                    "candidates": [
                        {"content": {"parts": [{"text": "Zoomed and boxed R1."}]}, "finishReason": "STOP"}
                    ]
                }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(payload)}\n\n".encode("utf-8"),
            )
        return httpx.Response(404)

    gemini_client = GeminiClient(FAKE_GEMINI_KEY, transport=httpx.MockTransport(handler))
    controller = _make_controller(qtbot, tmp_path, gemini_client, refine_enabled=True)
    try:
        cap = controller.capturer.capture_foreground(save=False)
        reply = await controller.submit_prompt("Box R1", capture=cap)
        assert reply is not None
        # No extra refine request because zoom_relative item is skipped
        assert len(seen_bodies) == 3

        assert controller._last_inspect_crop is not None
        crop_rect, img_size = controller._last_inspect_crop
        expected = crop_box_to_window_box((250.0, 250.0, 750.0, 750.0), crop_rect, img_size)
        anns = controller.guide_overlay.annotations
        assert len(anns) == 1
        assert abs(anns[0].y - round(expected[0])) <= 1.0
        assert abs(anns[0].x - round(expected[1])) <= 1.0
    finally:
        await controller.aclose()
