"""Unit tests for Phase 1 helper modules (context_builder, ui_elements, redact, task_state)."""

from __future__ import annotations

import io
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from ima.config import ImaSettings
from ima.controller.task_state import (
    OscillationTracker,
    action_may_open_overlay,
    should_attach_screenshot,
)
from ima.memory.context_builder import ContextBuilder, is_poisoned_tool_markup
from ima.memory.store import MemoryStore
from ima.models import CaptureResult, WindowInfo
from ima.security import redact as redact_mod
from ima.vision.ui_elements import UIElement, UIElementTable, diff_ui_tables


def _make_capture(
    tmp_path: Path,
    *,
    process_name: str,
    title: str,
    name: str = "cap.png",
) -> CaptureResult:
    path = tmp_path / name
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (20, 40, 60)).save(buf, "PNG")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
    return CaptureResult(
        window=WindowInfo(hwnd=11, process_name=process_name, title=title, rect=(0, 0, 32, 24)),
        image_bytes=buf.getvalue(),
        mime_type="image/png",
        width=32,
        height=24,
        saved_path=str(path),
    )


def _join_non_system_text(messages: list[dict]) -> str:
    chunks: list[str] = []
    for msg in messages[1:]:
        content = msg.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            chunks.extend(part.get("text", "") for part in content if part.get("type") == "text")
    return "\n".join(chunks)


# ------------------------------------------- 1. context_builder helpers ---


@pytest.mark.parametrize(
    "sample",
    [
        "<tool_call>{\"name\":\"click\"}</tool_call>",
        "<tool_calls>foo</tool_calls>",
        "<function_call>bar</function_call>",
        "<function_calls>baz</function_calls>",
        "output</invoke>",
        "<parameter name=\"x\">1</parameter>",
        "<||DSML|| invoke name=\"scroll\"></||DSML|| invoke>",
        "<||DSML|| calls></||DSML|| calls>",
        "dsml parameter leaked",
        "dsml function_calls payload",
    ],
)
def test_is_poisoned_tool_markup_detects_original_and_broadened_patterns(sample: str) -> None:
    assert is_poisoned_tool_markup(sample) is True


@pytest.mark.parametrize(
    "prose",
    [
        "",
        "The parameter controls how many API calls happen per minute.",
        "I will invoke the build step after checking the parameter list.",
        "This function calls the helper cleanly with no markup.",
        "Mentioning DSML as an acronym alone in prose is fine.",
    ],
)
def test_is_poisoned_tool_markup_avoids_prose_false_positives(prose: str) -> None:
    assert is_poisoned_tool_markup(prose) is False


def test_work_mode_isolates_same_generic_title_across_different_apps(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "ima.db")
    try:
        settings = ImaSettings(data_dir=tmp_path)
        sid = store.create_session("Settings Overlap")
        store.add_message(
            sid,
            "user",
            "Change Chrome download folder",
            app_name="chrome.exe",
            window_title="Settings",
        )
        store.add_message(
            sid,
            "assistant",
            "Updated Chrome downloads path.",
            app_name="chrome.exe",
            window_title="Settings",
        )
        store.add_message(
            sid,
            "user",
            "Turn on Night light",
            app_name=r"C:\Windows\ImmersiveControlPanel\SystemSettings.exe",
            window_title="Settings",
        )
        store.add_message(
            sid,
            "assistant",
            "Night light toggle is ready.",
            app_name=r"C:\Windows\ImmersiveControlPanel\SystemSettings.exe",
            window_title="Settings",
        )

        builder = ContextBuilder(store, settings)
        win_settings_cap = _make_capture(
            tmp_path,
            process_name="SystemSettings.exe",
            title="Settings",
        )
        msgs = builder.build_messages(
            sid,
            "Check Bluetooth devices",
            win_settings_cap,
            assistant_mode="work",
        )
        joined = _join_non_system_text(msgs)
        assert "Chrome download folder" not in joined
        assert "Updated Chrome downloads path." not in joined
        assert "Turn on Night light" in joined
        assert "Night light toggle is ready." in joined
    finally:
        store.close()


# -------------------------------------------- 2. diff_ui_tables helpers ---


def _table(items: list[tuple[str, str, str]]) -> UIElementTable:
    return UIElementTable(
        [UIElement(id=eid, role=role, name=name, rect=(i * 10, 0, 20, 20)) for i, (eid, role, name) in enumerate(items)]
    )


def test_diff_ui_tables_none_empty_and_no_change() -> None:
    curr = _table([("#1", "Button", "Save"), ("#2", "Button", "Cancel")])
    text, is_diff = diff_ui_tables(None, curr)
    assert is_diff is False
    assert text == curr.format_for_prompt()

    text, is_diff = diff_ui_tables(UIElementTable(), curr)
    assert is_diff is False
    assert text == curr.format_for_prompt()

    text, is_diff = diff_ui_tables(curr, UIElementTable())
    assert is_diff is False
    assert text == ""

    text, is_diff = diff_ui_tables(curr, curr)
    assert is_diff is True
    assert text == "No UI control changes (IDs unchanged)."


def test_diff_ui_tables_added_removed_reindexed_and_no_stale_id() -> None:
    prev = _table(
        [
            ("#1", "Button", "File"),
            ("#2", "Button", "Edit"),
            ("#3", "Button", "OldThing"),
            ("#4", "Button", "View"),
            ("#5", "Button", "Help"),
            ("#6", "Button", "About"),
        ]
    )
    curr = _table(
        [
            ("#1", "Button", "File"),
            ("#2", "Button", "Edit"),
            ("#3", "Button", "NewThing"),
            ("#4", "Button", "View"),
            ("#5", "Button", "Help"),
            ("#6", "Button", "About"),
        ]
    )
    text, is_diff = diff_ui_tables(prev, curr)
    assert is_diff is True
    assert "+ #3 [Button] NewThing" in text
    assert "- [Button] OldThing" in text
    assert "- #3" not in text

    # Middle insert shifts later controls and emits reindexed lines cleanly
    curr_shifted = _table(
        [
            ("#1", "Button", "File"),
            ("#2", "Button", "Edit"),
            ("#3", "Button", "OldThing"),
            ("#4", "Button", "Inserted"),
            ("#5", "Button", "View"),
            ("#6", "Button", "Help"),
            ("#7", "Button", "About"),
        ]
    )
    shifted_text, shifted_is_diff = diff_ui_tables(prev, curr_shifted)
    assert shifted_is_diff is True
    assert "+ #4 [Button] Inserted" in shifted_text
    assert "~ #5 [Button] View" in shifted_text
    assert "~ #6 [Button] Help" in shifted_text
    assert "~ #7 [Button] About" in shifted_text
    assert len(shifted_text) <= len(curr_shifted.format_for_prompt())


def test_diff_ui_tables_duplicate_names_and_max_items_truncation() -> None:
    prev = _table(
        [
            ("#1", "Button", "Delete"),
            ("#2", "Button", "Save"),
            ("#3", "Button", "Delete"),
            ("#4", "Button", "Cancel"),
            ("#5", "Button", "Apply"),
            ("#6", "Button", "Close"),
        ]
    )
    curr = _table(
        [
            ("#1", "Button", "Delete"),
            ("#2", "Button", "Save"),
            ("#3", "Button", "Delete"),
            ("#4", "Button", "Delete"),
            ("#5", "Button", "Cancel"),
            ("#6", "Button", "Apply"),
            ("#7", "Button", "Close"),
        ]
    )
    text, is_diff = diff_ui_tables(prev, curr)
    assert is_diff is True
    assert "+ #4 [Button] Delete" in text
    assert "~ #5 [Button] Cancel" in text
    assert "~ #6 [Button] Apply" in text
    assert "~ #7 [Button] Close" in text
    assert "- [Button] Delete" not in text

    # Removing one duplicate must not emit an old #id
    curr_fewer = _table(
        [
            ("#1", "Button", "Delete"),
            ("#2", "Button", "Save"),
            ("#3", "Button", "Cancel"),
            ("#4", "Button", "Apply"),
            ("#5", "Button", "Close"),
        ]
    )
    fewer_text, fewer_is_diff = diff_ui_tables(prev, curr_fewer)
    assert fewer_is_diff is True
    assert "- [Button] Delete" in fewer_text
    assert "- #3" not in fewer_text

    # Truncation appends (+N more changes) when capped below diff line count
    big_prev = _table([(f"#{i}", "Button", f"B{i}") for i in range(1, 11)])
    big_curr = _table(
        [
            ("#1", "Button", "New1"),
            ("#2", "Button", "New2"),
            ("#3", "Button", "B3"),
            ("#4", "Button", "B4"),
            ("#5", "Button", "B5"),
            ("#6", "Button", "B6"),
            ("#7", "Button", "B7"),
            ("#8", "Button", "B8"),
            ("#9", "Button", "B9"),
            ("#10", "Button", "B10"),
        ]
    )
    capped_text, capped_is_diff = diff_ui_tables(big_prev, big_curr, max_items=3)
    assert capped_is_diff is True
    lines = capped_text.splitlines()
    assert len(lines) == 4
    assert lines[-1] == "(+1 more changes)"


def test_diff_ui_tables_high_churn_and_longer_diff_fall_back_to_full() -> None:
    prev = _table([("#1", "Button", "A"), ("#2", "Button", "B"), ("#3", "Button", "C"), ("#4", "Button", "D")])
    curr_churn = _table([("#1", "Button", "X"), ("#2", "Button", "Y"), ("#3", "Button", "C"), ("#4", "Button", "D")])
    text, is_diff = diff_ui_tables(prev, curr_churn)
    assert is_diff is False
    assert text == curr_churn.format_for_prompt()

    # Inserting at #1 shifts every row so diff would exceed full table char length
    curr_front_insert = _table(
        [
            ("#1", "Button", "Top"),
            ("#2", "Button", "A"),
            ("#3", "Button", "B"),
            ("#4", "Button", "C"),
            ("#5", "Button", "D"),
        ]
    )
    front_text, front_is_diff = diff_ui_tables(prev, curr_front_insert)
    assert front_is_diff is False
    assert front_text == curr_front_insert.format_for_prompt()


# ----------------------------------------- 3. proxy_passwords cache ---


def test_proxy_passwords_caches_by_env_and_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    redact_mod._reset_proxy_cache()  # noqa: SLF001
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)

    now = {"t": 100.0}
    calls = {"n": 0}
    proxy_val = {"url": "http://user:pw%40one@proxy.local:8080"}

    def _fake_getproxies() -> dict[str, str]:
        calls["n"] += 1
        return {"https": proxy_val["url"]}

    monkeypatch.setattr(redact_mod.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(urllib.request, "getproxies", _fake_getproxies)

    try:
        for _ in range(25):
            assert redact_mod.proxy_passwords() == ["pw%40one", "pw@one"]
        assert calls["n"] == 1

        # Env change invalidates cache immediately
        proxy_val["url"] = "http://user:pw_two@proxy.local:8080"
        monkeypatch.setenv("HTTPS_PROXY", proxy_val["url"])
        assert redact_mod.proxy_passwords() == ["pw_two"]
        assert calls["n"] == 2

        # TTL expiration invalidates cache
        proxy_val["url"] = "http://user:pw_three@proxy.local:8080"
        now["t"] += redact_mod._PROXY_CACHE_TTL_S + 0.1  # noqa: SLF001
        assert redact_mod.proxy_passwords() == ["pw_three"]
        assert calls["n"] == 3
    finally:
        redact_mod._reset_proxy_cache()  # noqa: SLF001


# --------------------------------------------- 4. task_state helpers ---


def test_should_attach_screenshot_popup_override_and_overlay_detector() -> None:
    assert (
        should_attach_screenshot(
            is_first_round=False,
            window_changed=False,
            ui_control_count=20,
            action_may_open_popup=False,
        )
        is False
    )
    assert (
        should_attach_screenshot(
            is_first_round=False,
            window_changed=False,
            ui_control_count=20,
            action_may_open_popup=True,
        )
        is True
    )

    assert action_may_open_overlay("right_click", "Button", "Canvas") is True
    assert action_may_open_overlay("click", "MenuItem", "File") is True
    assert action_may_open_overlay("click", "ComboBox", "Font") is True
    assert action_may_open_overlay("ui_press", "Button", "More options") is True
    assert action_may_open_overlay("double_click", "TabItem", "Network") is True
    assert action_may_open_overlay("click", "Button", "Expand section") is True
    assert action_may_open_overlay("click", "Button", "Dropdown") is True
    assert action_may_open_overlay("click", "Button", "Submit") is False
    assert action_may_open_overlay("click", "Table", "Database") is False
    assert action_may_open_overlay("scroll", "Menu", "File") is False
    assert action_may_open_overlay("type_text", "Edit", "Options") is False


def test_oscillation_tracker_detects_alternating_no_change_2_cycle() -> None:
    tracker = OscillationTracker(window_size=6)
    tracker.record("click(#1)", False, 100)
    tracker.record("click(#2)", False, 100)
    tracker.record("click(#1)", False, 100)
    assert tracker.detect_cycle() is None
    tracker.record("click(#2)", False, 100)
    assert tracker.detect_cycle() == ("click(#1)", "click(#2)")

    # Any screen_changed=True in the last 4 entries breaks the cycle
    changed_tracker = OscillationTracker(window_size=6)
    changed_tracker.record("click(#1)", False, 100)
    changed_tracker.record("click(#2)", True, 100)
    changed_tracker.record("click(#1)", False, 100)
    changed_tracker.record("click(#2)", False, 100)
    assert changed_tracker.detect_cycle() is None

    # Earlier changed step outside the last 4 entries does not hide a fresh cycle
    changed_tracker.record("click(#1)", False, 100)
    changed_tracker.record("click(#2)", False, 100)
    assert changed_tracker.detect_cycle() == ("click(#1)", "click(#2)")

    # Different hwnd breaks the cycle
    hwnd_tracker = OscillationTracker(window_size=6)
    hwnd_tracker.record("click(#1)", False, 100)
    hwnd_tracker.record("click(#2)", False, 101)
    hwnd_tracker.record("click(#1)", False, 100)
    hwnd_tracker.record("click(#2)", False, 100)
    assert hwnd_tracker.detect_cycle() is None

    # A, A, A, A is handled separately by no_change_streak
    repeat_tracker = OscillationTracker(window_size=6)
    for _ in range(4):
        repeat_tracker.record("click(#1)", False, 100)
    assert repeat_tracker.detect_cycle() is None

    repeat_tracker.reset()
    assert repeat_tracker.detect_cycle() is None
