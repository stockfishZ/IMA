"""Wake-word spotting (openWakeWord) + global Alt+Space hotkey with clean fallbacks.

Every optional dependency (openwakeword, a trained ``hey_ima.onnx`` model, a
microphone, the Win32 hotkey slot) is probed defensively: when something is
missing the listener keeps working with whatever remains and never raises.

``on_wake(source)`` receives ``"hotkey"`` or ``"wake_word"`` and is invoked from
a background thread - marshal to the Qt thread inside the callback.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

import numpy as np

from ima.config import ImaSettings

log = logging.getLogger(__name__)

OWW_FRAME_SAMPLES = 1280  # 80 ms @ 16 kHz, the chunk size openWakeWord expects
SAMPLE_RATE = 16000


def _load_openwakeword() -> Any | None:
    """Import openwakeword lazily; ``None`` when not installed or unusable."""
    try:
        import openwakeword  # noqa: F401
        import openwakeword.model  # noqa: F401

        return sys.modules["openwakeword"]
    except Exception as exc:
        log.info("openwakeword unavailable (%s); using hotkey only", exc)
        return None


class WakeWordDetector:
    """Thresholded, cooldown-debounced wrapper around a ``predict(frame) -> scores`` callable."""

    def __init__(
        self,
        predict: Callable[[np.ndarray], Mapping[str, float]],
        phrase: str,
        threshold: float,
        cooldown_s: float,
        on_detect: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._predict = predict
        self.phrase = phrase
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._on_detect = on_detect
        self._clock = clock
        self._last_fire: float | None = None

    def process(self, frame: np.ndarray) -> bool:
        scores = self._predict(frame)
        if not scores or max(scores.values()) < self.threshold:
            return False
        now = self._clock()
        if self._last_fire is not None and now - self._last_fire < self.cooldown_s:
            return False
        self._last_fire = now
        self._on_detect()
        return True


class HotkeyBackend(Protocol):
    def start(self, callback: Callable[[], None]) -> bool: ...
    def stop(self) -> None: ...


class Win32HotkeyBackend:
    """Global ``Alt+Space`` via ``RegisterHotKey`` on a private message-loop thread."""

    _MOD_ALT = 0x0001
    _MOD_NOREPEAT = 0x4000
    _VK_SPACE = 0x20
    _WM_HOTKEY = 0x0312
    _WM_QUIT = 0x0012
    _HOTKEY_ID = 0x1A01

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None

    def start(self, callback: Callable[[], None]) -> bool:
        if sys.platform != "win32" or self._thread is not None:
            return False
        ready = threading.Event()
        result: dict[str, Any] = {"ok": False}
        self._thread = threading.Thread(
            target=self._run, args=(callback, ready, result), name="ima-hotkey", daemon=True
        )
        self._thread.start()
        ready.wait(timeout=2.0)
        if not result["ok"]:
            self._thread = None
        return bool(result["ok"])

    def _run(self, callback: Callable[[], None], ready: threading.Event, result: dict[str, Any]) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]

        registered = False
        try:
            registered = bool(
                user32.RegisterHotKey(None, self._HOTKEY_ID, self._MOD_ALT | self._MOD_NOREPEAT, self._VK_SPACE)
            )
            self._thread_id = kernel32.GetCurrentThreadId()
            result["ok"] = registered
            if not registered:
                log.warning("Alt+Space is already claimed by another app (error %s)", ctypes.get_last_error())
        finally:
            ready.set()
        if not registered:
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self._WM_HOTKEY and msg.wParam == self._HOTKEY_ID:
                    try:
                        callback()
                    except Exception:
                        log.exception("hotkey callback failed")
        finally:
            user32.UnregisterHotKey(None, self._HOTKEY_ID)

    def stop(self) -> None:
        thread, thread_id = self._thread, self._thread_id
        self._thread = self._thread_id = None
        if thread is None:
            return
        if thread_id is not None and sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(thread_id, self._WM_QUIT, 0, 0)
        thread.join(timeout=2.0)


class WakeWordListener:
    """Always-on trigger source: openWakeWord ("Hey IMA") plus global Alt+Space."""

    def __init__(
        self,
        on_wake: Callable[[str], None],
        settings: ImaSettings,
        *,
        hotkey_backend: HotkeyBackend | None = None,
        threshold: float = 0.5,
        cooldown_s: float = 2.0,
    ) -> None:
        self._on_wake = on_wake
        self._settings = settings
        self._hotkey: HotkeyBackend = hotkey_backend or Win32HotkeyBackend()
        self._threshold = threshold
        self._cooldown_s = cooldown_s
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self.hotkey_active = False
        self.wake_word_active = False

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop.clear()
        try:
            self.hotkey_active = bool(self._hotkey.start(lambda: self._emit("hotkey")))
        except Exception:
            log.exception("hotkey backend failed to start")
            self.hotkey_active = False
        if self._settings.wake_word_enabled:
            self._start_wake_word()

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop.set()
        try:
            self._hotkey.stop()
        except Exception:
            log.exception("hotkey backend failed to stop")
        self.hotkey_active = False
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self.wake_word_active = False

    def pause(self) -> None:
        """Discard mic frames (e.g. while the recorder owns the microphone)."""
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def trigger_hotkey(self) -> None:
        """Programmatic equivalent of pressing Alt+Space (also used by orb click/tests)."""
        self._emit("hotkey")

    # ------------------------------------------------------------------ internals
    def _emit(self, source: str) -> None:
        try:
            self._on_wake(source)
        except Exception:
            log.exception("on_wake callback raised")

    def _model_path(self) -> Path | None:
        name = f"{self._settings.wake_phrase}.onnx"
        for base in (self._settings.data_dir, self._settings.project_root):
            candidate = Path(base) / "models" / name
            if candidate.is_file():
                return candidate
        return None

    def _start_wake_word(self) -> None:
        oww = _load_openwakeword()
        if oww is None:
            return
        model_path = self._model_path()
        if model_path is None:
            log.info("No %s.onnx wake-word model found; hotkey only", self._settings.wake_phrase)
            return
        try:
            model_cls = getattr(getattr(oww, "model", None), "Model", None) or oww.Model
            model = model_cls(wakeword_models=[str(model_path)], inference_framework="onnx")
        except Exception:
            log.exception("openwakeword model failed to load; hotkey only")
            return
        self._thread = threading.Thread(
            target=self._listen, args=(model,), name="ima-wakeword", daemon=True
        )
        self._thread.start()

    def _listen(self, model: Any) -> None:
        detector = WakeWordDetector(
            predict=lambda frame: model.predict(frame),
            phrase=self._settings.wake_phrase,
            threshold=self._threshold,
            cooldown_s=self._cooldown_s,
            on_detect=lambda: self._emit("wake_word"),
        )
        try:
            import sounddevice as sd

            with sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=OWW_FRAME_SAMPLES
            ) as stream:
                self.wake_word_active = True
                while not self._stop.is_set():
                    data, _ = stream.read(OWW_FRAME_SAMPLES)
                    if self._paused.is_set():
                        continue
                    detector.process(np.ascontiguousarray(data[:, 0]))
        except Exception as exc:  # no microphone / PortAudio error -> hotkey-only mode
            log.warning("Wake-word listening stopped: %s", exc)
        finally:
            self.wake_word_active = False
