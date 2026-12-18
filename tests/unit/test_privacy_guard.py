"""Privacy Guard + ScreenCapturer pre-capture blackout tests (Review Focus #2)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.vision.capture import PrivacyBlockedError, ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


def _win(process: str, title: str, hwnd: int = 101) -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=process, title=title, rect=(0, 0, 800, 600))


@pytest.fixture()
def settings(tmp_path: Path) -> ImaSettings:
    return ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "screenshots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )


@pytest.fixture()
def guard(settings: ImaSettings) -> PrivacyGuard:
    return PrivacyGuard(settings)


@pytest.mark.parametrize(
    "process,title",
    [
        ("Bitwarden.exe", "Bitwarden"),
        ("BITWARDEN.EXE", "Vault"),
        ("bitwarden", "Vault"),  # missing .exe
        (r"C:\Program Files\1Password\1Password.exe", "1Password"),
        ("KeePassXC.exe", "Database.kdbx"),
        ("keepass.exe", "KeePass"),
        ("consent.exe", "User Account Control"),
        ("Code.exe", ".env - Visual Studio Code"),
        ("Code.exe", ".ENV.local - Visual Studio Code"),
        ("chrome.exe", "Bank of Somewhere - InPrivate"),
        ("msedge.exe", "New tab - InPrivate - Microsoft Edge"),
        ("chrome.exe", "New Incognito Tab - Google Chrome"),
        ("explorer.exe", "Credential Manager"),
        ("notepad.exe", "id_rsa - Notepad"),
        ("notepad.exe", "SECRETS.txt - Notepad"),
        ("chrome.exe", "Reset your PASSWORD - Chrome"),
        ("chrome.exe", "Online BANKING | Login"),
        # unicode / invisible character bypass attempts
        ("Code.exe", ".e\u200bnv - Visual Studio Code"),
        ("chrome.exe", "\uff29\uff2e\uff30\uff32\uff29\uff36\uff21\uff34\uff25 browsing"),  # fullwidth INPRIVATE
        ("Bit\u200bwarden.exe", "Vault"),
    ],
)
def test_blocks_sensitive_windows_case_insensitively(guard: PrivacyGuard, process: str, title: str) -> None:
    blocked, reason = guard.check_window(_win(process, title))
    assert blocked is True
    assert reason  # human readable reason for the HUD


@pytest.mark.parametrize(
    "process,title",
    [
        ("LTspice.exe", "Buck_5V.asc - LTspice XVII"),
        ("chrome.exe", "LM2596 Datasheet - DigiKey"),
        ("Code.exe", "policy.py - IMA - Visual Studio Code"),
        ("explorer.exe", "Environment variables"),  # not a ".env" file
    ],
)
def test_allows_normal_engineering_windows(guard: PrivacyGuard, process: str, title: str) -> None:
    blocked, reason = guard.check_window(_win(process, title))
    assert blocked is False
    assert reason is None


def test_manual_privacy_shield_blocks_everything_until_disabled(guard: PrivacyGuard) -> None:
    window = _win("LTspice.exe", "Buck_5V.asc")
    assert guard.check_window(window) == (False, None)
    guard.set_manual_shield(True)
    blocked, reason = guard.check_window(window)
    assert blocked and "shield" in reason.lower()
    guard.set_manual_shield(False)
    assert guard.check_window(window) == (False, None)


def test_custom_denylist_from_settings(settings: ImaSettings) -> None:
    settings.privacy_blocked_processes = ["MyVault.exe"]
    settings.privacy_blocked_title_keywords = ["Top Secret"]
    custom = PrivacyGuard(settings)
    assert custom.check_window(_win("myvault.exe", "x"))[0]
    assert custom.check_window(_win("a.exe", "TOP SECRET plan"))[0]
    assert not custom.check_window(_win("bitwarden.exe", "x"))[0]  # replaced, not merged


# ---------------------------------------------------------------- capture ---


def _fake_grab(size: tuple[int, int]):
    calls: list[tuple[int, int, int, int]] = []

    def grab(rect: tuple[int, int, int, int]) -> Image.Image:
        calls.append(rect)
        return Image.new("RGB", size, (140, 59, 247))

    return grab, calls


def test_capture_raises_before_reading_pixels_when_blocked(settings: ImaSettings, guard: PrivacyGuard) -> None:
    grab, calls = _fake_grab((800, 600))
    cap = ScreenCapturer(
        settings, guard, window_provider=lambda: _win("Bitwarden.exe", "Bitwarden"), grab_fn=grab
    )
    with pytest.raises(PrivacyBlockedError) as exc:
        cap.capture_foreground()
    assert calls == []  # not a single pixel read
    assert "Bitwarden" in str(exc.value)
    assert exc.value.window.process_name == "Bitwarden.exe"
    assert list(settings.screenshots_dir.glob("*")) == []  # nothing saved


def test_capture_blocked_by_manual_shield(settings: ImaSettings, guard: PrivacyGuard) -> None:
    grab, calls = _fake_grab((800, 600))
    cap = ScreenCapturer(settings, guard, window_provider=lambda: _win("LTspice.exe", "x"), grab_fn=grab)
    guard.set_manual_shield(True)
    with pytest.raises(PrivacyBlockedError):
        cap.capture_foreground()
    assert calls == []


def test_capture_resizes_to_1440_longest_edge_and_saves(settings: ImaSettings, guard: PrivacyGuard) -> None:
    grab, calls = _fake_grab((3000, 2000))
    cap = ScreenCapturer(settings, guard, window_provider=lambda: _win("LTspice.exe", "Buck_5V.asc"), grab_fn=grab)
    result = cap.capture_foreground()
    assert calls == [(0, 0, 800, 600)]
    assert max(result.width, result.height) == 1440
    assert result.width == 1440 and result.height == 960
    assert result.mime_type == "image/webp"
    decoded = Image.open(io.BytesIO(result.image_bytes))
    assert decoded.size == (1440, 960)
    assert result.saved_path and Path(result.saved_path).exists()
    assert Path(result.saved_path).parent == settings.screenshots_dir


def test_capture_small_window_not_upscaled_and_save_false(settings: ImaSettings, guard: PrivacyGuard) -> None:
    grab, _ = _fake_grab((640, 480))
    cap = ScreenCapturer(settings, guard, window_provider=lambda: _win("LTspice.exe", "x"), grab_fn=grab)
    result = cap.capture_foreground(save=False)
    assert (result.width, result.height) == (640, 480)
    assert result.saved_path is None


@pytest.mark.parametrize(
    "class_name,proc,title,rect,ex_style,cloaked,expected",
    [
        ("Shell_TrayWnd", "explorer.exe", "", (0, 1020, 1920, 1080), 0, False, False),
        ("TopLevelWindowForOverflowXamlIsland", "explorer.exe", "System tray overflow window.", (1480, 835, 1773, 1028), 0, False, False),
        ("Progman", "explorer.exe", "Program Manager", (0, 0, 1920, 1080), 0, False, False),
        ("WorkerW", "explorer.exe", "", (0, 0, 1920, 1080), 0, False, False),
        ("ApplicationFrameWindow", "Settings.exe", "Settings", (0, 0, 1200, 900), 0, True, False),
        ("Chrome_WidgetWin_1", "chrome.exe", "Overlay", (10, 10, 800, 600), 0x00000080, False, False),
        ("Chrome_WidgetWin_1", "chrome.exe", "Popup", (10, 10, 800, 600), 0x08000000, False, False),
        ("CabinetWClass", "explorer.exe", "", (0, 0, 1200, 800), 0, False, False),
        ("CabinetWClass", "explorer.exe", "Projects", (0, 0, 1200, 800), 0, False, True),
        ("Chrome_WidgetWin_1", "chrome.exe", "ima_colab_gateway.ipynb - Colab", (0, 0, 1920, 1020), 0, False, True),
        ("Chrome_WidgetWin_1", "Antigravity.exe", "IMA Architecture Review", (0, 0, 1920, 1020), 0, False, True),
        ("Chrome_WidgetWin_1", "Bitwarden.exe", "Bitwarden", (100, 100, 900, 700), 0, False, True),
        ("#32770", "explorer.exe", "Credential Manager", (100, 100, 900, 700), 0, False, True),
    ],
)
def test_capturable_window_meta_filters_shell_chrome_and_keeps_real_or_sensitive_apps(
    class_name: str,
    proc: str,
    title: str,
    rect: tuple[int, int, int, int],
    ex_style: int,
    cloaked: bool,
    expected: bool,
) -> None:
    from ima.vision.capture import _is_capturable_window_meta

    assert (
        _is_capturable_window_meta(
            class_name,
            proc,
            title,
            rect,
            ex_style=ex_style,
            cloaked=cloaked,
        )
        is expected
    )
