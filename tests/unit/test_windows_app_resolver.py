"""Focused unit tests for instant open-app normalization, Windows app discovery, and policy safety."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from ima.actions import executor as executor_mod
from ima.actions import policy as policy_mod
from ima.actions.executor import (
    _default_open_app,
    clear_app_index_cache,
    resolve_windows_app,
)
from ima.actions.instant import InstantCommandMatcher
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.models import ActionProposal, ActionType, PermissionTier


def _make_settings(tmp_path: Path) -> ImaSettings:
    return ImaSettings(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "ima.db",
        screenshots_dir=tmp_path / "data" / "shots",
        audit_jsonl_path=tmp_path / "data" / "logs" / "audit.jsonl",
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
    )


def _open_app_proposal(app: str) -> ActionProposal:
    return ActionProposal(
        id="p1",
        action_type=ActionType.OPEN_APP,
        tier=PermissionTier.LOW_IMPACT,
        payload=app,
        label=f"Open {app}",
        requires_approval=True,
    )


@pytest.fixture(autouse=True)
def _reset_app_cache():
    clear_app_index_cache()
    yield
    clear_app_index_cache()


@pytest.mark.parametrize(
    ("utterance", "expected_app"),
    [
        ("open up Chrome", "Chrome"),
        ("open Google Chrome", "Google Chrome"),
        ("launch Discord", "Discord"),
        ("launch up the Google Chrome app", "Google Chrome"),
        ("start up Spotify", "Spotify"),
        ("start Edge", "Edge"),
        ("pull up Discord", "Discord"),
        ("bring up VS Code", "VS Code"),
        ("please open up my Chrome app please!", "Chrome"),
    ],
)
def test_instant_open_app_filler_verb_normalization(tmp_path: Path, utterance: str, expected_app: str) -> None:
    matcher = InstantCommandMatcher(default_root=tmp_path)
    match = matcher.match(utterance)
    assert match is not None, utterance
    assert match.action_type == ActionType.OPEN_APP
    assert match.args == {"app": expected_app}


@pytest.mark.parametrize(
    "utterance",
    [
        "open up",
        "open up.",
        "open up please",
        "open up it",
        "open up that",
        "open it",
        "open that",
        "open up the app",
        "launch up",
        "start up",
        "start over",
        "pull up",
        "bring up",
        "open up chrome and check email",
    ],
)
def test_instant_open_app_rejects_vague_or_empty_targets(tmp_path: Path, utterance: str) -> None:
    matcher = InstantCommandMatcher(default_root=tmp_path)
    assert matcher.match(utterance) is None


def test_instant_open_up_url_still_matches_open_url(tmp_path: Path) -> None:
    matcher = InstantCommandMatcher(default_root=tmp_path)
    match = matcher.match("open up github.com")
    assert match is not None
    assert match.action_type == ActionType.OPEN_URL
    assert match.args == {"url": "https://github.com"}


def test_resolve_windows_app_app_paths_registry_mock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_exe = tmp_path / "chrome.exe"
    fake_exe.write_bytes(b"MZ")

    class _FakeKey:
        def __init__(self, path: str) -> None:
            self.path = path

        def __enter__(self) -> "_FakeKey":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    app_paths_root = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    registry = {
        (1, f"{app_paths_root}\\chrome.exe"): f'"{fake_exe}"',
    }

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=0,
        HKEY_LOCAL_MACHINE=1,
        OpenKey=lambda hive, subkey: (
            _FakeKey(subkey)
            if (hive, subkey) in registry or subkey == app_paths_root
            else (_ for _ in ()).throw(FileNotFoundError(subkey))
        ),
        QueryValueEx=lambda key, name: (
            (registry[(1, key.path)], 1)
            if name == "" and (1, key.path) in registry
            else (_ for _ in ()).throw(FileNotFoundError(name))
        ),
        EnumKey=lambda _key, _idx: (_ for _ in ()).throw(OSError("no more keys")),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    resolved = resolve_windows_app(
        "Google Chrome",
        start_menu_dirs=[],
        install_dirs=[],
        which_fn=lambda _name: None,
    )
    assert resolved == str(fake_exe)


def test_resolve_windows_app_start_menu_skips_noise_and_caches(tmp_path: Path) -> None:
    menu = tmp_path / "Start Menu" / "Programs"
    sub = menu / "Chrome Apps"
    sub.mkdir(parents=True)

    (menu / "Uninstall Discord.lnk").write_bytes(b"")
    (menu / "Discord Setup.lnk").write_bytes(b"")
    (menu / "Discord Updater.lnk").write_bytes(b"")
    (menu / "Discord Help.lnk").write_bytes(b"")
    good_discord = menu / "Discord.lnk"
    good_discord.write_bytes(b"")

    (sub / "Google Chrome Helper App.lnk").write_bytes(b"")
    good_chrome = menu / "Google Chrome.lnk"
    good_chrome.write_bytes(b"")

    assert (
        resolve_windows_app(
            "Discord",
            app_paths_lookup=lambda _c: None,
            start_menu_dirs=[menu],
            install_dirs=[],
            which_fn=lambda _n: None,
        )
        == str(good_discord)
    )
    assert (
        resolve_windows_app(
            "chrome",
            app_paths_lookup=lambda _c: None,
            start_menu_dirs=[menu],
            install_dirs=[],
            which_fn=lambda _n: None,
        )
        == str(good_chrome)
    )

    # New shortcut added after index build should remain invisible until cache is cleared.
    new_app = menu / "Obsidian.lnk"
    new_app.write_bytes(b"")
    assert (
        resolve_windows_app(
            "Obsidian",
            app_paths_lookup=lambda _c: None,
            start_menu_dirs=[menu],
            install_dirs=[],
            which_fn=lambda _n: None,
        )
        is None
    )
    clear_app_index_cache()
    assert (
        resolve_windows_app(
            "Obsidian",
            app_paths_lookup=lambda _c: None,
            start_menu_dirs=[menu],
            install_dirs=[],
            which_fn=lambda _n: None,
        )
        == str(new_app)
    )

    # Uninstall-only shortcuts must never be returned.
    (menu / "Uninstall OnlyApp.lnk").write_bytes(b"")
    clear_app_index_cache()
    assert (
        resolve_windows_app(
            "OnlyApp",
            app_paths_lookup=lambda _c: None,
            start_menu_dirs=[menu],
            install_dirs=[],
            which_fn=lambda _n: None,
        )
        is None
    )


def test_resolve_windows_app_chrome_install_dir_fallback(tmp_path: Path) -> None:
    chrome_exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome_exe.parent.mkdir(parents=True)
    chrome_exe.write_bytes(b"MZ")

    resolved = resolve_windows_app(
        "chrome",
        app_paths_lookup=lambda _c: None,
        start_menu_dirs=[],
        install_dirs=[tmp_path],
        which_fn=lambda _n: None,
    )
    assert resolved == str(chrome_exe)


def test_resolve_windows_app_ignores_same_named_cwd_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "chrome").mkdir()
    monkeypatch.chdir(tmp_path)
    resolved = resolve_windows_app(
        "chrome",
        app_paths_lookup=lambda _c: None,
        start_menu_dirs=[],
        install_dirs=[],
        which_fn=lambda _n: None,
    )
    assert resolved is None


def test_default_open_app_launches_lnk_via_startfile_and_exe_via_popen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lnk = tmp_path / "Discord.lnk"
    lnk.write_bytes(b"")
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"MZ")

    started: list[str] = []
    popens: list[list[str]] = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "startfile", lambda p: started.append(p), raising=False)
    monkeypatch.setattr(executor_mod.subprocess, "Popen", lambda args, **_kw: popens.append(list(args)))

    monkeypatch.setattr(executor_mod, "resolve_windows_app", lambda _name: str(lnk))
    assert _default_open_app("Discord") is True
    assert started == [str(lnk)]
    assert popens == []

    monkeypatch.setattr(executor_mod, "resolve_windows_app", lambda _name: str(exe))
    assert _default_open_app("chrome") is True
    assert popens == [[str(exe)]]

    monkeypatch.setattr(executor_mod, "resolve_windows_app", lambda _name: None)
    assert _default_open_app("definitely_missing_app") is False


def test_policy_keeps_system_and_admin_tools_gated_and_rust_consistent(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    policy = ActionPolicy(settings)

    for blocked in ("cmd.exe", "powershell.exe", "regedit.exe", "diskpart"):
        dec = policy.evaluate(_open_app_proposal(blocked))
        assert dec.allowed is False
        assert dec.tier == PermissionTier.HARD_BLOCKED

    for gated in ("taskmgr.exe", "task manager", "wt.exe", "terminal", "chrome", "Google Chrome"):
        dec = policy.evaluate(_open_app_proposal(gated))
        assert dec.allowed is True
        assert dec.requires_approval is True

    # Verify SAFE_AUTO_OPEN_APPS stays unchanged and consistent with Python fallback / Rust.
    assert "taskmgr" not in policy_mod.SAFE_AUTO_OPEN_APPS
    assert "task manager" not in policy_mod.SAFE_AUTO_OPEN_APPS
    assert policy_mod._is_safe_auto_open_app("chrome") is False
    assert policy_mod._is_safe_auto_open_app("notepad") is True
