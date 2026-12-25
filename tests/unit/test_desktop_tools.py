"""Unit tests for ima/actions/desktop_tools.py (no real desktop/IO side effects)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ima.actions.desktop_tools import (
    focus_window_by_target,
    format_click_echo,
    grep_files_bounded,
    list_windows_text,
    patch_file_exact,
    read_clipboard_text,
    resolve_row_target,
    wait_seconds,
)
from ima.models import WindowInfo
from ima.vision.ui_elements import UIElement


def _win(hwnd: int, proc: str, title: str, rect=(0, 0, 100, 100)) -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=proc, title=title, rect=rect)


# ------------------------------------------------------------------ list ---


def test_list_windows_text_empty():
    assert list_windows_text(windows_fn=lambda **_: []) == "No visible windows."
    assert list_windows_text(max_windows=0, windows_fn=lambda **_: [_win(1, "a.exe", "A")]) == "No visible windows."


def test_list_windows_text_formats_numbered_lines_and_caps():
    wins = [
        _win(123, "chrome.exe", "GitHub", (100, 200, 500, 450)),
        _win(456, "code.exe", "README", (0, 0, 800, 600)),
        _win(789, "notes.exe", "Scratch", (10, 10, 410, 310)),
    ]
    seen_caps: list[int] = []

    def fake(max_windows=32):
        seen_caps.append(max_windows)
        return wins

    out = list_windows_text(max_windows=2, windows_fn=fake)
    assert seen_caps == [2]
    lines = out.splitlines()
    assert lines == [
        '0. [hwnd=123] chrome.exe — "GitHub" (100,200,400,250)',
        '1. [hwnd=456] code.exe — "README" (0,0,800,600)',
    ]


# ----------------------------------------------------------------- focus ---


def test_focus_window_by_target_rejects_empty():
    ok, out, err = focus_window_by_target("", windows_fn=lambda **_: [])
    assert not ok and out == "" and "empty" in err.lower()
    ok2, _, err2 = focus_window_by_target("   ", windows_fn=lambda **_: [])
    assert not ok2 and "empty" in err2.lower()


def test_focus_window_matches_hwnd_process_stem_title_substring():
    wins = [
        _win(10, "notepad.exe", "notes.txt"),
        _win(20, "chrome.exe", "Docs - Google Chrome"),
        _win(30, "code.exe", "main.py - VS Code"),
    ]
    focused: list[int] = []

    def focus(hwnd: int) -> None:
        focused.append(hwnd)

    for target, expected_hwnd in [
        (20, 20),
        ("20", 20),
        ("chrome", 20),
        ("chrome.exe", 20),
        ("docs - google chrome", 20),
        ("MAIN.PY", 30),
        ("notepad", 10),
        ("goog", 20),
    ]:
        ok, out, err = focus_window_by_target(target, windows_fn=lambda **_: wins, focus_fn=focus)
        assert ok, (target, err)
        assert f"hwnd={expected_hwnd}" in out
        assert focused[-1] == expected_hwnd


def test_focus_window_process_exact_beats_title_substring():
    wins = [
        _win(1, "browser.exe", "chrome settings"),
        _win(2, "chrome.exe", "Some Page"),
    ]
    seen: list[int] = []
    ok, out, _ = focus_window_by_target(
        "chrome", windows_fn=lambda **_: wins, focus_fn=lambda h: seen.append(h)
    )
    assert ok and seen == [2] and "hwnd=2" in out


def test_focus_window_no_match_and_focus_denied_and_raises():
    wins = [_win(5, "chrome.exe", "Page")]
    ok, out, err = focus_window_by_target("firefox", windows_fn=lambda **_: wins, focus_fn=lambda h: None)
    assert not ok and out == "" and "No visible window" in err
    ok2, _, err2 = focus_window_by_target(
        "chrome", windows_fn=lambda **_: wins, focus_fn=lambda h: False
    )
    assert not ok2 and "denied" in err2.lower()

    def boom(hwnd: int) -> None:
        raise RuntimeError("kaboom")

    ok3, _, err3 = focus_window_by_target("chrome", windows_fn=lambda **_: wins, focus_fn=boom)
    assert not ok3 and "kaboom" in err3


# ------------------------------------------------------------- clipboard ---


def test_read_clipboard_empty():
    for value in (None, ""):
        ok, out, err = read_clipboard_text(lambda v=value: v)
        assert ok and err is None and out == "Clipboard is empty."


def test_read_clipboard_redacts_secrets():
    secret = "sk-abcdefghijklmnop1234"
    ok, out, err = read_clipboard_text(lambda: f"token is {secret} and Authorization: Bearer supersecrettoken")
    assert ok and err is None
    assert secret not in out
    assert "supersecrettoken" not in out
    assert "[REDACTED]" in out


def test_read_clipboard_truncates_and_reports_errors():
    ok, out, err = read_clipboard_text(lambda: "x" * 50, max_chars=10)
    assert ok and err is None
    assert out.endswith("... (truncated)")
    assert out.splitlines()[0] == "x" * 10

    def boom():
        raise OSError("no clipboard")

    ok2, out2, err2 = read_clipboard_text(boom)
    assert not ok2 and out2 == "" and "no clipboard" in err2


# ------------------------------------------------------------------ wait ---


def test_wait_seconds_clamps_and_slices():
    sleeps: list[float] = []
    ok, out, err = wait_seconds(-5, sleep_fn=sleeps.append)
    assert ok and err is None
    assert sum(sleeps) == pytest.approx(0.1)
    assert max(sleeps) <= 0.05 + 1e-9

    sleeps.clear()
    ok2, _, _ = wait_seconds(60, sleep_fn=sleeps.append)
    assert ok2 and sum(sleeps) == pytest.approx(10.0)
    assert all(s <= 0.05 + 1e-9 for s in sleeps)


def test_wait_seconds_cancel_pre_set_and_mid_wait():
    event = threading.Event()
    event.set()
    sleeps: list[float] = []
    ok, out, err = wait_seconds(1.0, cancel_event=event, sleep_fn=sleeps.append)
    assert not ok and out == "" and err == "Wait cancelled"
    assert sleeps == []

    event2 = threading.Event()

    def sleep_and_cancel(chunk: float) -> None:
        sleeps.append(chunk)
        if len(sleeps) >= 2:
            event2.set()

    sleeps.clear()
    ok2, out2, err2 = wait_seconds(1.0, cancel_event=event2, sleep_fn=sleep_and_cancel)
    assert not ok2 and out2 == "" and err2 == "Wait cancelled"
    assert len(sleeps) == 2


# ----------------------------------------------------------------- patch ---


def test_patch_file_exact_success_and_crlf_preserved(tmp_path):
    target = tmp_path / "note.txt"
    target.write_bytes(b"line1\r\nhello world\r\nline3\r\n")
    ok, out, err = patch_file_exact(
        target, "hello world", "goodbye", allowed_roots=[tmp_path]
    )
    assert ok and err is None and "replaced 1 occurrence" in out
    assert target.read_bytes() == b"line1\r\ngoodbye\r\nline3\r\n"
    leftovers = [p.name for p in tmp_path.iterdir() if ".ima.tmp" in p.name]
    assert leftovers == []


def test_patch_file_exact_empty_not_found_and_ambiguous(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("dup dup", encoding="utf-8")
    ok, _, err = patch_file_exact(target, "", "x", allowed_roots=[tmp_path])
    assert not ok and "old_text" in err
    ok, _, err = patch_file_exact(target, "missing", "x", allowed_roots=[tmp_path])
    assert not ok and "not found" in err
    ok, _, err = patch_file_exact(target, "dup", "x", allowed_roots=[tmp_path])
    assert not ok and "2" in err and "replace_all" in err
    assert target.read_text(encoding="utf-8") == "dup dup"


def test_patch_file_exact_replace_all(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("dup dup dup", encoding="utf-8")
    ok, out, err = patch_file_exact(
        target, "dup", "one", allowed_roots=[tmp_path], replace_all=True
    )
    assert ok and err is None and "replaced 3 occurrence" in out
    assert target.read_text(encoding="utf-8") == "one one one"


def test_patch_file_exact_rejects_outside_roots_sensitive_and_missing(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("a", encoding="utf-8")
    ok, _, err = patch_file_exact(outside, "a", "b", allowed_roots=[root])
    assert not ok and "outside allowed roots" in err

    env_file = root / ".env"
    env_file.write_text("A=1", encoding="utf-8")
    ok, _, err = patch_file_exact(env_file, "A=1", "A=2", allowed_roots=[root])
    assert not ok and "sensitive" in err.lower()

    ok, _, err = patch_file_exact(root / "missing.txt", "a", "b", allowed_roots=[root])
    assert not ok and "File not found" in err

    # Path traversal through `..` must resolve and be rejected.
    ok, _, err = patch_file_exact(root / ".." / "outside.txt", "a", "b", allowed_roots=[root])
    assert not ok and "outside allowed roots" in err


# ------------------------------------------------------------------ grep ---


def test_grep_files_bounded_formats_and_redacts(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text(
        "first line\nNEEDLE here\nAPI sk-abcdef1234567890\n", encoding="utf-8"
    )
    ok, out, err = grep_files_bounded(tmp_path, "needle", allowed_roots=[tmp_path])
    assert ok and err is None
    line = out.splitlines()[0]
    assert line.startswith("sub/a.txt:2: ")
    assert "NEEDLE here" in line

    ok2, out2, _ = grep_files_bounded(tmp_path, "sk-abcdef", allowed_roots=[tmp_path])
    assert ok2 and "sk-abcdef1234567890" not in out2 and "[REDACTED]" in out2


def test_grep_files_bounded_case_sensitive_and_literal_and_invalid_regex(tmp_path):
    (tmp_path / "a.txt").write_text("Needle\nneedle\n", encoding="utf-8")
    ok, out, _ = grep_files_bounded(
        tmp_path, "Needle", allowed_roots=[tmp_path], case_sensitive=True
    )
    assert ok and len(out.splitlines()) == 1 and ":1:" in out

    ok2, out2, _ = grep_files_bounded(
        tmp_path, "NEEDLE", allowed_roots=[tmp_path], case_sensitive=False
    )
    assert ok2 and len(out2.splitlines()) == 2

    (tmp_path / "b.txt").write_text("a+b(c)\n", encoding="utf-8")
    ok3, out3, _ = grep_files_bounded(
        tmp_path, "a+b(c)", allowed_roots=[tmp_path], literal=True
    )
    assert ok3 and "b.txt:1:" in out3

    ok4, _, err4 = grep_files_bounded(tmp_path, "[unclosed", allowed_roots=[tmp_path])
    assert not ok4 and "Invalid regex" in err4


def test_grep_files_bounded_skips_dirs_sensitive_binary_large(tmp_path):
    for d in (".git", "node_modules", ".venv", "__pycache__"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "hit.txt").write_text("secretneedle", encoding="utf-8")
    (tmp_path / ".env").write_text("secretneedle=1", encoding="utf-8")
    (tmp_path / ".env.local").write_text("secretneedle=1", encoding="utf-8")
    (tmp_path / "credentials.json").write_text('{"secretneedle": 1}', encoding="utf-8")
    (tmp_path / "binary.dat").write_bytes(b"secretneedle\x00more")
    (tmp_path / "big.txt").write_text("secretneedle " + "x" * 500, encoding="utf-8")
    (tmp_path / "ok.txt").write_text("here is secretneedle\n", encoding="utf-8")

    ok, out, err = grep_files_bounded(
        tmp_path,
        "secretneedle",
        allowed_roots=[tmp_path],
        max_bytes_per_file=100,
    )
    assert ok and err is None
    lines = out.splitlines()
    assert lines == ["ok.txt:1: here is secretneedle"]


def test_grep_files_bounded_glob_max_matches_truncation_and_errors(tmp_path):
    for name in ("a.txt", "b.txt", "c.log"):
        (tmp_path / name).write_text("hit\nhit\n", encoding="utf-8")
    ok, out, _ = grep_files_bounded(
        tmp_path, "hit", allowed_roots=[tmp_path], glob_pattern="*.txt", max_matches=1
    )
    assert ok
    lines = out.splitlines()
    assert len(lines) == 2 and lines[-1] == "(truncated)" and lines[0].startswith("a.txt:1:")

    root = tmp_path / "inside"
    root.mkdir()
    ok2, _, err2 = grep_files_bounded(
        tmp_path, "hit", allowed_roots=[root]
    )
    assert not ok2 and "outside allowed roots" in err2

    ok3, _, err3 = grep_files_bounded(
        tmp_path / "nope", "hit", allowed_roots=[tmp_path]
    )
    assert not ok3 and "not found" in err3


def test_grep_files_bounded_line_clipped_to_160(tmp_path):
    (tmp_path / "long.txt").write_text("hit " + "y" * 300 + "\n", encoding="utf-8")
    ok, out, _ = grep_files_bounded(tmp_path, "hit", allowed_roots=[tmp_path])
    assert ok
    matched_line = out.splitlines()[0].split(": ", 1)[1]
    assert len(matched_line) == 160


def test_grep_files_bounded_clips_search_line_to_4096(tmp_path):
    (tmp_path / "far.txt").write_text("x" * 5000 + "needle\n", encoding="utf-8")
    (tmp_path / "near.txt").write_text("needle\n", encoding="utf-8")
    ok, out, _ = grep_files_bounded(tmp_path, "needle", allowed_roots=[tmp_path])
    assert ok
    assert "near.txt:1: needle" in out
    assert "far.txt" not in out


def test_grep_files_bounded_skips_symlinks_and_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("needle\n", encoding="utf-8")
    (root / "ok.txt").write_text("needle\n", encoding="utf-8")
    escape = root / "escape.txt"
    try:
        escape.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    ok, out, err = grep_files_bounded(root, "needle", allowed_roots=[root])
    assert ok and err is None
    assert out.splitlines() == ["ok.txt:1: needle"]
    assert "escape.txt" not in out


def test_grep_files_bounded_skips_symlink_entries(tmp_path, monkeypatch):
    (tmp_path / "link.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "ok.txt").write_text("needle\n", encoding="utf-8")
    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        return self.name == "link.txt" or real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    ok, out, err = grep_files_bounded(tmp_path, "needle", allowed_roots=[tmp_path])
    assert ok and err is None
    assert out.splitlines() == ["ok.txt:1: needle"]


def test_grep_files_bounded_rejects_resolved_path_outside_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("needle\n", encoding="utf-8")
    (root / "ok.txt").write_text("needle\n", encoding="utf-8")
    (root / "evil.txt").write_text("needle\n", encoding="utf-8")
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "evil.txt":
            return real_resolve(outside, strict=False)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    ok, out, err = grep_files_bounded(root, "needle", allowed_roots=[root])
    assert ok and err is None
    assert out.splitlines() == ["ok.txt:1: needle"]


def test_grep_files_bounded_enforces_scan_deadline(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 10.0

    monkeypatch.setattr("ima.actions.desktop_tools.time.monotonic", fake_monotonic)
    ok, out, err = grep_files_bounded(tmp_path, "needle", allowed_roots=[tmp_path])
    assert ok and err is None
    assert "a.txt" not in out


# ----------------------------------------------------------- row resolve ---


def _el(eid: str, role: str, name: str, rect) -> UIElement:
    return UIElement(id=eid, role=role, name=name, rect=rect)


def test_resolve_row_target_picks_smallest_contained_clickable():
    row = _el("1", "ListItem", "Row", (0, 0, 400, 40))
    big = _el("2", "Hyperlink", "Title", (10, 5, 200, 30))
    small = _el("3", "Button", "Open", (350, 5, 40, 30))
    outside = _el("4", "Button", "Outside", (390, 5, 40, 30))
    equal = _el("5", "Hyperlink", "Overlay", (0, 0, 400, 40))
    non_clickable = _el("6", "Text", "Inner", (20, 5, 10, 10))
    elements = [big, outside, equal, non_clickable, small]
    assert resolve_row_target(elements, row) is small


def test_resolve_row_target_fallbacks():
    row = _el("1", "ListItem", "Row", (0, 0, 400, 40))
    link = _el("2", "Hyperlink", "Row", (0, 0, 400, 40))  # same area -> not strictly smaller
    assert resolve_row_target([link], row) is row
    button = _el("3", "Button", "Plain Button", (10, 10, 50, 20))
    assert resolve_row_target([button], button) is button
    assert resolve_row_target([], row) is row


def test_resolve_row_target_ignores_generic_text_containers():
    text = _el("4", "Text", "Row", (0, 0, 200, 20))
    checkbox = _el("5", "CheckBox", "Select", (10, 2, 16, 16))
    assert resolve_row_target([checkbox], text) is text
    tree = _el("6", "TreeItem", "Node", (0, 0, 200, 20))
    assert resolve_row_target([checkbox], tree) is checkbox
    data = _el("7", "DataItem", "Cell", (0, 0, 200, 20))
    assert resolve_row_target([checkbox], data) is checkbox


# ------------------------------------------------------------------ echo ---


def test_format_click_echo_full_and_minimal():
    assert (
        format_click_echo(
            640,
            410,
            button="left",
            clicks=1,
            element_id="12",
            actual_role="Button",
            actual_name="Save",
        )
        == 'Clicked #12 [Button] "Save" at (640, 410) [left x1]'
    )
    assert format_click_echo(5, 6) == "Clicked at (5, 6) [left x1]"
    assert (
        format_click_echo(5, 6, button="right", clicks=2, element_id="#7", actual_role="MenuItem")
        == "Clicked #7 [MenuItem] at (5, 6) [right x2]"
    )


def test_format_click_echo_mismatch_suffix():
    out = format_click_echo(
        1,
        2,
        element_id="3",
        expected_name="Submit",
        actual_role="Button",
        actual_name="Save",
    )
    assert out == 'Clicked #3 [Button] "Save" at (1, 2) [left x1] (expected "Submit", actual "Save")'
    same = format_click_echo(
        1, 2, expected_name="save", actual_role="Button", actual_name="SAVE"
    )
    assert "expected" not in same
    only_expected = format_click_echo(1, 2, expected_name="Submit")
    assert "expected" not in only_expected and '"Submit"' not in only_expected
    only_actual = format_click_echo(1, 2, actual_role="Button", actual_name="Save")
    assert "expected" not in only_actual
