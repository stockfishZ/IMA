"""Wake-word spotting (openWakeWord) + global Alt+Space hotkey with clean fallbacks.

Every optional dependency (openwakeword, a trained ``hey_ima.onnx`` model, a
microphone, the Win32 hotkey slot) is probed defensively: when something is
missing the listener keeps working with whatever remains and never raises.

``on_wake(source)`` receives ``"hotkey"`` or ``"wake_word"`` and is invoked from
a background thread - marshal to the Qt thread inside the callback.
"""

from __future__ import annotations

import logging
import math
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

import numpy as np

from ima.audio.recorder import SharedMicRingBuffer
from ima.config import ImaSettings

log = logging.getLogger(__name__)

OWW_FRAME_SAMPLES = 1280  # 80 ms @ 16 kHz, the chunk size openWakeWord expects
SAMPLE_RATE = 16000

DEFAULT_WAKE_HOTKEYS: tuple[str, ...] = ("Alt+Space", "Ctrl+Shift+Space", "Ctrl+Alt+Space")

_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
_VK_PAUSE = 0x13
_VK_SPACE = 0x20

_MOD_MAP: dict[str, int] = {
    "alt": _MOD_ALT,
    "ctrl": _MOD_CONTROL,
    "control": _MOD_CONTROL,
    "shift": _MOD_SHIFT,
    "win": _MOD_WIN,
    "super": _MOD_WIN,
}
_KEY_MAP: dict[str, int] = {
    "space": _VK_SPACE,
    "pause": _VK_PAUSE,
    **{f"f{i}": 0x70 + (i - 1) for i in range(1, 13)},
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
}


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse a hotkey spec like ``'Ctrl+Shift+Space'`` into Win32 ``(modifiers, vk)``."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"Invalid hotkey spec: {spec!r}")
    parts = [p.strip().lower() for p in spec.split("+")]
    if any(not p for p in parts):
        raise ValueError(f"Invalid hotkey spec: {spec!r}")
    mods = 0
    vk: int | None = None
    for part in parts:
        if part in _MOD_MAP:
            if vk is not None:
                raise ValueError(f"Modifier {part!r} must precede key in hotkey spec: {spec!r}")
            mods |= _MOD_MAP[part]
        elif part in _KEY_MAP:
            if vk is not None:
                raise ValueError(f"Multiple keys in hotkey spec: {spec!r}")
            vk = _KEY_MAP[part]
        else:
            raise ValueError(f"Unknown key or modifier {part!r} in hotkey spec: {spec!r}")
    if vk is None:
        raise ValueError(f"Missing key in hotkey spec: {spec!r}")
    return mods, vk


def _load_sherpa_onnx() -> Any | None:
    """Import sherpa_onnx lazily; ``None`` when not installed or unusable."""
    try:
        import sherpa_onnx

        return sherpa_onnx
    except Exception as exc:
        log.info("sherpa_onnx unavailable (%s); checking openwakeword fallback", exc)
        return None


def _default_wake_variants(wake_phrase: str) -> list[tuple[str, float, float]]:
    """Return upper-case phrase variants with ``(phrase, delta_boost, delta_threshold)``."""
    norm = (wake_phrase or "hey_ima").strip().lower().replace("-", "_").replace(" ", "_")
    if norm in ("hey_ima", "ima"):
        return [
            ("HEY IMA", 0.0, -0.02),
            ("AI IMA", 0.0, -0.02),
            ("AY IMA", 0.0, -0.02),
            ("HEY IMMA", -0.1, 0.0),
            ("HEY EMMA", -0.2, 0.02),
            ("HEY EEMA", 0.0, -0.02),
            ("HEY I MA", 0.0, -0.02),
            ("HI IMA", 0.0, -0.02),
            ("HI AMAS", -0.1, 0.0),
            ("OKAY IMA", 0.0, -0.02),
            ("OKAY AMAZ", -0.1, 0.0),
        ]
    custom = " ".join(wake_phrase.replace("_", " ").replace("-", " ").upper().split())
    return [(custom or "HEY IMA", 0.0, 0.0)]


def _pick_kws_onnx(model_dir: Path, prefix: str, *, prefer_int8: bool) -> Path | None:
    all_matches = sorted(model_dir.glob(f"{prefix}*.onnx"))
    if not all_matches:
        return None
    int8_matches = [p for p in all_matches if p.name.endswith(".int8.onnx")]
    fp_matches = [p for p in all_matches if not p.name.endswith(".int8.onnx")]
    if prefer_int8 and int8_matches:
        return int8_matches[0]
    if not prefer_int8 and fp_matches:
        return fp_matches[0]
    return all_matches[0]


def _build_bpe_keywords_file(model_dir: Path, wake_phrase: str, boost: float, threshold: float) -> Path:
    """Encode wake-word variants into SentencePiece BPE tokens for sherpa-onnx KeywordSpotter."""
    import sentencepiece as spm

    bpe_path = model_dir / "bpe.model"
    if not bpe_path.is_file():
        raise FileNotFoundError(f"Missing bpe.model in {model_dir}")
    sp = spm.SentencePieceProcessor(model_file=str(bpe_path))

    lines: list[str] = []
    for phrase, d_boost, d_thresh in _default_wake_variants(wake_phrase):
        pieces = [str(tok).strip() for tok in sp.encode(phrase, out_type=str) if str(tok).strip()]
        if not pieces:
            continue
        p_boost = max(0.0, float(boost) + d_boost)
        p_thresh = max(0.01, min(0.99, float(threshold) + d_thresh))
        label = "_".join(phrase.split())
        lines.append(f"{' '.join(pieces)} :{p_boost:.2f} #{p_thresh:.2f} @{label}")

    if not lines:
        raise ValueError(f"Could not tokenize wake phrase {wake_phrase!r} with {bpe_path}")

    out_path = model_dir / "hey_ima_keywords.txt"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


class SherpaKwsDetector:
    """Streaming open-vocabulary keyword spotter powered by ``sherpa_onnx``."""

    def __init__(
        self,
        model_dir: Path,
        phrase: str,
        *,
        threshold: float = 0.25,
        boost: float = 1.5,
        cooldown_s: float = 1.5,
        on_detect: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
        sherpa_mod: Any | None = None,
    ) -> None:
        sherpa = sherpa_mod or _load_sherpa_onnx()
        if sherpa is None:
            raise RuntimeError("sherpa_onnx is unavailable")

        tokens = model_dir / "tokens.txt"
        encoder = _pick_kws_onnx(model_dir, "encoder-", prefer_int8=True)
        decoder = _pick_kws_onnx(model_dir, "decoder-", prefer_int8=False)
        joiner = _pick_kws_onnx(model_dir, "joiner-", prefer_int8=True)
        if not tokens.is_file() or encoder is None or decoder is None or joiner is None:
            raise FileNotFoundError(f"Incomplete sherpa-onnx KWS model files in {model_dir}")

        keywords_file = _build_bpe_keywords_file(model_dir, phrase, boost=boost, threshold=threshold)
        self._kws = sherpa.KeywordSpotter(
            tokens=str(tokens),
            encoder=str(encoder),
            decoder=str(decoder),
            joiner=str(joiner),
            keywords_file=str(keywords_file),
            num_threads=2,
            sample_rate=SAMPLE_RATE,
            max_active_paths=8,
            keywords_score=float(boost),
            keywords_threshold=float(threshold),
            provider="cpu",
        )
        self._stream = self._kws.create_stream()
        self.phrase = phrase
        self.cooldown_s = cooldown_s
        self._on_detect = on_detect
        self._clock = clock
        self._last_fire: float | None = None
        self._running_peak: float = 0.25

    def reset(self) -> None:
        self._running_peak = 0.25
        self._kws.reset_stream(self._stream)

    def _apply_agc(self, samples: np.ndarray) -> np.ndarray:
        """Apply gentle streaming AGC so quiet laptop mics reach keyword-spotting levels."""
        if samples.size == 0:
            return samples
        rms = float(np.sqrt(np.mean(samples * samples)))
        peak = float(np.max(np.abs(samples)))
        if rms < 0.0025 or peak <= 0.0:
            self._running_peak = max(0.20, self._running_peak * 0.99)
            return samples
        self._running_peak = max(peak, self._running_peak * 0.96)
        gain = min(6.0, 0.75 / max(self._running_peak, 0.08))
        if gain <= 1.05:
            return samples
        return np.clip(samples * gain, -1.0, 1.0).astype(np.float32, copy=False)

    def process(self, frame: np.ndarray) -> str | None:
        samples = np.asarray(frame, dtype=np.float32) / 32768.0
        if samples.ndim > 1:
            samples = samples[:, 0]
        samples = self._apply_agc(np.ascontiguousarray(samples, dtype=np.float32))
        self._stream.accept_waveform(SAMPLE_RATE, samples)
        while self._kws.is_ready(self._stream):
            self._kws.decode_stream(self._stream)
        hit = (self._kws.get_result(self._stream) or "").strip()
        if not hit:
            return None
        self._kws.reset_stream(self._stream)
        now = self._clock()
        if self._last_fire is not None and now - self._last_fire < self.cooldown_s:
            return None
        self._last_fire = now
        self._on_detect()
        return hit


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
    """Global wake hotkey via ``RegisterHotKey`` with ordered fallback candidates."""

    _MOD_ALT = _MOD_ALT
    _MOD_CONTROL = _MOD_CONTROL
    _MOD_SHIFT = _MOD_SHIFT
    _MOD_WIN = _MOD_WIN
    _MOD_NOREPEAT = _MOD_NOREPEAT
    _VK_SPACE = _VK_SPACE
    _WM_HOTKEY = 0x0312
    _WM_QUIT = 0x0012
    _HOTKEY_ID = 0x1A01
    _ERROR_HOTKEY_ALREADY_REGISTERED = 1409

    def __init__(self, hotkeys: Sequence[str] = DEFAULT_WAKE_HOTKEYS) -> None:
        self._hotkeys: tuple[str, ...] = tuple(hotkeys)
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self.active_hotkey: str | None = None
        self.used_fallback: bool = False
        self.failed_hotkeys: list[tuple[str, int]] = []
        self.last_error: str = ""

    @staticmethod
    def _configure_win32():
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
        ]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        return user32, kernel32

    def start(self, callback: Callable[[], None]) -> bool:
        if sys.platform != "win32" or self._thread is not None:
            return False
        self.active_hotkey = None
        self.used_fallback = False
        self.failed_hotkeys = []
        self.last_error = ""
        ready = threading.Event()
        result: dict[str, Any] = {"ok": False}
        self._thread = threading.Thread(
            target=self._run, args=(callback, ready, result), name="ima-hotkey", daemon=True
        )
        self._thread.start()
        if not ready.wait(timeout=2.0):
            self.last_error = "Hotkey thread did not initialize in time"
            self.stop()
            return False
        if not result["ok"]:
            self.stop()
        return bool(result["ok"])

    def _run(self, callback: Callable[[], None], ready: threading.Event, result: dict[str, Any]) -> None:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = self._configure_win32()
        msg = wintypes.MSG()
        # Ensure message queue exists before publishing _thread_id.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = int(kernel32.GetCurrentThreadId())

        registered = False
        failed: list[tuple[str, int]] = []
        try:
            for idx, combo in enumerate(self._hotkeys):
                try:
                    mods, vk = parse_hotkey(combo)
                except ValueError as exc:
                    log.warning("Skipping invalid wake hotkey %r: %s", combo, exc)
                    failed.append((combo, 0))
                    continue

                ctypes.set_last_error(0)
                ok = bool(user32.RegisterHotKey(None, self._HOTKEY_ID, mods | self._MOD_NOREPEAT, vk))
                err = 0
                if not ok:
                    err = int(ctypes.get_last_error())
                    if err != self._ERROR_HOTKEY_ALREADY_REGISTERED:
                        ctypes.set_last_error(0)
                        ok = bool(user32.RegisterHotKey(None, self._HOTKEY_ID, mods, vk))
                        if not ok:
                            err = int(ctypes.get_last_error()) or err

                if ok:
                    registered = True
                    self.active_hotkey = combo
                    self.used_fallback = idx > 0
                    self.failed_hotkeys = failed
                    self.last_error = ""
                    if failed:
                        skipped = ", ".join(f"{h} (err {e})" for h, e in failed)
                        log.warning("Wake hotkey fallback active: %s (unavailable: %s)", combo, skipped)
                    break

                failed.append((combo, err))

            if not registered:
                self.active_hotkey = None
                self.used_fallback = False
                self.failed_hotkeys = failed
                summary = ", ".join(f"{h} (err {e})" for h, e in failed) or "none configured"
                self.last_error = f"No wake hotkey available: {summary}"
                log.warning("%s", self.last_error)

            result["ok"] = registered
        finally:
            ready.set()
        if not registered:
            return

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
        self.active_hotkey = None
        self.used_fallback = False
        if thread is None:
            return
        if thread_id is not None and sys.platform == "win32":
            from ctypes import wintypes

            user32, _ = self._configure_win32()
            user32.PostThreadMessageW(wintypes.DWORD(thread_id), self._WM_QUIT, 0, 0)
        thread.join(timeout=2.0)


class WakeWordListener:
    """Always-on trigger source: openWakeWord ("Hey IMA") plus global wake hotkey."""

    def __init__(
        self,
        on_wake: Callable[[str], None],
        settings: ImaSettings,
        *,
        hotkey_backend: HotkeyBackend | None = None,
        wake_hotkeys: Sequence[str] | None = None,
        threshold: float | None = None,
        cooldown_s: float = 2.0,
        shared_ring: SharedMicRingBuffer | None = None,
        ring_seconds: float = 2.0,
        mic_hub: Any | None = None,
    ) -> None:
        self._on_wake = on_wake
        self._settings = settings
        self._wake_hotkeys: tuple[str, ...] = (
            tuple(wake_hotkeys) if wake_hotkeys is not None else DEFAULT_WAKE_HOTKEYS
        )
        self._hotkey: HotkeyBackend = hotkey_backend or Win32HotkeyBackend(hotkeys=self._wake_hotkeys)
        self._threshold = (
            float(threshold)
            if threshold is not None
            else float(getattr(settings, "wake_word_threshold", 0.18))
        )
        self._oww_threshold = float(threshold) if threshold is not None else 0.5
        self._boost = float(getattr(settings, "wake_word_boost", 1.7))
        self._cooldown_s = cooldown_s
        self._ring_seconds = max(0.25, float(ring_seconds))
        self._mic_hub: Any | None = mic_hub
        hub_ring = getattr(mic_hub, "shared_ring", None) if mic_hub is not None else None
        self._owns_shared_ring: bool = False
        if shared_ring is not None:
            self.shared_ring: SharedMicRingBuffer | None = shared_ring
        elif hub_ring is not None and getattr(settings, "wake_word_enabled", False):
            self.shared_ring = hub_ring
        elif getattr(settings, "wake_word_enabled", False):
            self.shared_ring = SharedMicRingBuffer(
                int(round(SAMPLE_RATE * self._ring_seconds)), sample_rate=SAMPLE_RATE
            )
            self._owns_shared_ring = True
        else:
            self.shared_ring = None
        self._hub_sub_name: str = f"wake_word_{id(self)}"
        self._hub_queue: queue.Queue[bytes | None] | None = None
        self._hub_subscribed: bool = False
        self._hub_needs_reset = threading.Event()
        self._ring_lock = threading.Lock()
        self._wake_active_capture = False
        self._post_wake_samples = 0
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._unpaused = threading.Event()
        self._unpaused.set()
        self._mic_released = threading.Event()
        self._mic_released.set()
        self._thread: threading.Thread | None = None
        self._started = False
        self.hotkey_active = False
        self.wake_word_active = False
        self.backend_name: str = "none"

    @property
    def active_hotkey(self) -> str | None:
        return getattr(self._hotkey, "active_hotkey", None)

    @property
    def used_fallback(self) -> bool:
        return bool(getattr(self._hotkey, "used_fallback", False))

    @property
    def failed_hotkeys(self) -> list[tuple[str, int]]:
        return list(getattr(self._hotkey, "failed_hotkeys", []))

    @property
    def hotkey_warning(self) -> str:
        if self.used_fallback and self.active_hotkey:
            unavailable = ", ".join(h for h, _err in self.failed_hotkeys)
            if unavailable:
                return f"{unavailable} unavailable; using {self.active_hotkey}"
            return f"Using fallback hotkey {self.active_hotkey}"
        if self._started and not self.hotkey_active:
            last = str(getattr(self._hotkey, "last_error", "") or "")
            return last or "Global wake hotkey unavailable"
        return ""

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop.clear()
        self._paused.clear()
        self._unpaused.set()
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
        self._unpaused.set()
        if self._hub_subscribed and self._mic_hub is not None:
            try:
                self._mic_hub.unsubscribe(self._hub_sub_name)
            except Exception:
                pass
            self._hub_subscribed = False
        hq = self._hub_queue
        if hq is not None:
            try:
                hq.put_nowait(None)
            except queue.Full:
                try:
                    hq.get_nowait()
                except queue.Empty:
                    pass
                try:
                    hq.put_nowait(None)
                except queue.Full:
                    pass
        try:
            self._hotkey.stop()
        except Exception:
            log.exception("hotkey backend failed to stop")
        self.hotkey_active = False
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._hub_queue = None
        self.wake_word_active = False
        self.backend_name = "none"
        with self._ring_lock:
            self._wake_active_capture = False
            self._post_wake_samples = 0
        if self.shared_ring is not None and (
            self._mic_hub is None
            or self.shared_ring is not getattr(self._mic_hub, "shared_ring", None)
        ):
            self.shared_ring.clear()

    def pause(self, wait_timeout: float = 0.25) -> None:
        """Release the mic stream while the recorder owns the microphone."""
        self._unpaused.clear()
        self._paused.set()
        if self._mic_hub is not None:
            self._hub_needs_reset.set()
            self.wake_word_active = False
            hq = self._hub_queue
            if hq is not None:
                while True:
                    try:
                        hq.get_nowait()
                    except queue.Empty:
                        break
            self._mic_released.set()
            return
        self._mic_released.wait(timeout=wait_timeout)

    def resume(self) -> None:
        with self._ring_lock:
            self._wake_active_capture = False
            self._post_wake_samples = 0
        self._paused.clear()
        self._unpaused.set()
        if self._mic_hub is not None and self._hub_subscribed and not self._stop.is_set():
            self.wake_word_active = True

    def get_pre_roll_pcm16(
        self,
        *,
        max_ms: int = 1200,
        default_ms: int = 500,
        include_margin_ms: int = 160,
        clear: bool = False,
    ) -> np.ndarray:
        """Return trailing post-wake PCM16 audio from ``shared_ring`` for seamless recorder handoff."""
        ring = self.shared_ring
        if ring is None:
            return np.empty(0, dtype=np.int16)
        with self._ring_lock:
            if self._wake_active_capture:
                post_ms = int(math.ceil(self._post_wake_samples * 1000.0 / SAMPLE_RATE))
                want_ms = min(max(1, int(max_ms)), max(int(include_margin_ms), post_ms + int(include_margin_ms)))
                self._wake_active_capture = False
                self._post_wake_samples = 0
            else:
                want_ms = min(max(1, int(max_ms)), max(0, int(default_ms)))
        if want_ms <= 0:
            if clear:
                ring.clear()
            return np.empty(0, dtype=np.int16)
        return ring.drain_last_ms(want_ms) if clear else ring.snapshot_last_ms(want_ms)

    def trigger_hotkey(self) -> None:
        """Programmatic equivalent of pressing Alt+Space (also used by orb click/tests)."""
        self._emit("hotkey")

    # ------------------------------------------------------------------ internals
    def _record_mic_frame(self, mono: np.ndarray) -> None:
        ring = self.shared_ring
        if ring is None:
            return
        ring.push(mono)
        with self._ring_lock:
            if self._wake_active_capture:
                self._post_wake_samples += int(mono.size)

    def _emit_wake_word(self) -> None:
        with self._ring_lock:
            self._wake_active_capture = True
            self._post_wake_samples = 0
        self._emit("wake_word")

    def _emit(self, source: str) -> None:
        try:
            self._on_wake(source)
        except Exception:
            log.exception("on_wake callback raised")

    def _kws_model_dir(self) -> Path | None:
        for base in (self._settings.data_dir, self._settings.project_root):
            kws_root = Path(base) / "models" / "kws"
            if not kws_root.is_dir():
                continue
            candidates = sorted(kws_root.glob("sherpa-onnx-kws-*")) + [kws_root]
            for cand in candidates:
                if (cand / "tokens.txt").is_file() and (cand / "bpe.model").is_file():
                    return cand
        return None

    def _model_path(self) -> Path | None:
        name = f"{self._settings.wake_phrase}.onnx"
        for base in (self._settings.data_dir, self._settings.project_root):
            candidate = Path(base) / "models" / name
            if candidate.is_file():
                return candidate
        return None

    def _start_wake_word(self) -> None:
        kws_dir = self._kws_model_dir()
        if kws_dir is not None:
            sherpa = _load_sherpa_onnx()
            if sherpa is not None:
                try:
                    detector = SherpaKwsDetector(
                        kws_dir,
                        self._settings.wake_phrase,
                        threshold=self._threshold,
                        boost=self._boost,
                        cooldown_s=self._cooldown_s,
                        on_detect=self._emit_wake_word,
                        sherpa_mod=sherpa,
                    )
                    self.backend_name = "sherpa_kws"
                    if self._mic_hub is not None:
                        self._start_mic_hub_consumer(detector, reset_on_resume=True, thread_name="ima-wakeword-kws")
                        return
                    self._thread = threading.Thread(
                        target=self._listen_sherpa, args=(detector,), name="ima-wakeword-kws", daemon=True
                    )
                    self._thread.start()
                    return
                except Exception:
                    log.exception("sherpa_onnx KWS failed to start; trying openwakeword fallback")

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
        self.backend_name = "openwakeword"
        if self._mic_hub is not None:
            detector = WakeWordDetector(
                predict=lambda frame: model.predict(frame),
                phrase=self._settings.wake_phrase,
                threshold=self._oww_threshold,
                cooldown_s=self._cooldown_s,
                on_detect=self._emit_wake_word,
            )
            self._start_mic_hub_consumer(detector, reset_on_resume=False, thread_name="ima-wakeword")
            return
        self._thread = threading.Thread(
            target=self._listen, args=(model,), name="ima-wakeword", daemon=True
        )
        self._thread.start()

    def _start_mic_hub_consumer(self, detector: Any, *, reset_on_resume: bool, thread_name: str) -> None:
        assert self._mic_hub is not None
        frame_q: queue.Queue[bytes | None] = queue.Queue(maxsize=128)
        self._hub_queue = frame_q
        hub_ring = getattr(self._mic_hub, "shared_ring", None)
        shares_hub_ring = self.shared_ring is not None and self.shared_ring is hub_ring

        def _on_hub_frame(pcm_bytes: bytes, _rms: float) -> None:
            if self._stop.is_set() or self._paused.is_set():
                return
            sample_count = len(pcm_bytes) // 2
            if sample_count <= 0:
                return
            if shares_hub_ring:
                with self._ring_lock:
                    if self._wake_active_capture:
                        self._post_wake_samples += sample_count
            elif self.shared_ring is not None:
                mono = np.frombuffer(pcm_bytes[: sample_count * 2], dtype="<i2").copy()
                self._record_mic_frame(mono)
            try:
                frame_q.put_nowait(pcm_bytes)
            except queue.Full:
                try:
                    frame_q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    frame_q.put_nowait(pcm_bytes)
                except queue.Full:
                    pass

        self._mic_hub.subscribe(self._hub_sub_name, _on_hub_frame)
        self._hub_subscribed = True
        self._mic_released.set()
        self.wake_word_active = not self._paused.is_set()
        self._thread = threading.Thread(
            target=self._listen_mic_hub,
            args=(detector, frame_q, reset_on_resume),
            name=thread_name,
            daemon=True,
        )
        self._thread.start()

    def _listen_mic_hub(
        self,
        detector: Any,
        frame_q: queue.Queue[bytes | None],
        reset_on_resume: bool,
    ) -> None:
        buf = bytearray()
        chunk_bytes = OWW_FRAME_SAMPLES * 2
        self._hub_needs_reset.clear()
        try:
            while not self._stop.is_set():
                if self._paused.is_set():
                    self._hub_needs_reset.set()
                    buf.clear()
                    self.wake_word_active = False
                    self._unpaused.wait(timeout=0.2)
                    continue
                if self._hub_needs_reset.is_set():
                    self._hub_needs_reset.clear()
                    buf.clear()
                    if reset_on_resume and hasattr(detector, "reset"):
                        detector.reset()
                    self.wake_word_active = True
                try:
                    raw = frame_q.get(timeout=0.1)
                except queue.Empty:
                    continue
                if raw is None or self._stop.is_set():
                    break
                if self._paused.is_set():
                    continue
                if self._hub_needs_reset.is_set():
                    self._hub_needs_reset.clear()
                    buf.clear()
                    if reset_on_resume and hasattr(detector, "reset"):
                        detector.reset()
                    self.wake_word_active = True
                buf.extend(raw)
                while len(buf) >= chunk_bytes and not self._stop.is_set() and not self._paused.is_set():
                    piece = bytes(buf[:chunk_bytes])
                    del buf[:chunk_bytes]
                    mono = np.frombuffer(piece, dtype="<i2").copy()
                    detector.process(mono)
        except Exception as exc:
            log.warning("Wake-word MicHub consumer stopped: %s", exc)
        finally:
            self.wake_word_active = False
            self._mic_released.set()

    def _listen_sherpa(self, detector: SherpaKwsDetector) -> None:
        try:
            import sounddevice as sd
            from ima.audio.recorder import resolve_input_device

            pref = getattr(self._settings, "mic_device", "")
            device = resolve_input_device(pref) if pref else None
            stream_kw: dict[str, Any] = {
                "samplerate": SAMPLE_RATE,
                "channels": 1,
                "dtype": "int16",
                "blocksize": OWW_FRAME_SAMPLES,
            }
            if device is not None:
                stream_kw["device"] = device

            while not self._stop.is_set():
                if self._paused.is_set():
                    self.wake_word_active = False
                    self._mic_released.set()
                    self._unpaused.wait(timeout=0.5)
                    continue
                detector.reset()
                self._mic_released.clear()
                if self._paused.is_set() or self._stop.is_set():
                    self._mic_released.set()
                    continue
                try:
                    with sd.InputStream(**stream_kw) as stream:
                        self.wake_word_active = True
                        while not self._stop.is_set() and not self._paused.is_set():
                            data, _ = stream.read(OWW_FRAME_SAMPLES)
                            if self._paused.is_set() or self._stop.is_set():
                                break
                            mono = np.ascontiguousarray(data[:, 0])
                            self._record_mic_frame(mono)
                            detector.process(mono)
                finally:
                    self.wake_word_active = False
                    self._mic_released.set()
        except Exception as exc:  # no microphone / PortAudio error -> hotkey-only mode
            log.warning("Wake-word listening stopped: %s", exc)
        finally:
            self.wake_word_active = False
            self._mic_released.set()

    def _listen(self, model: Any) -> None:
        detector = WakeWordDetector(
            predict=lambda frame: model.predict(frame),
            phrase=self._settings.wake_phrase,
            threshold=self._oww_threshold,
            cooldown_s=self._cooldown_s,
            on_detect=self._emit_wake_word,
        )
        try:
            import sounddevice as sd

            while not self._stop.is_set():
                if self._paused.is_set():
                    self.wake_word_active = False
                    self._mic_released.set()
                    self._unpaused.wait(timeout=0.5)
                    continue
                self._mic_released.clear()
                if self._paused.is_set() or self._stop.is_set():
                    self._mic_released.set()
                    continue
                try:
                    with sd.InputStream(
                        samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=OWW_FRAME_SAMPLES
                    ) as stream:
                        self.wake_word_active = True
                        while not self._stop.is_set() and not self._paused.is_set():
                            data, _ = stream.read(OWW_FRAME_SAMPLES)
                            if self._paused.is_set() or self._stop.is_set():
                                break
                            mono = np.ascontiguousarray(data[:, 0])
                            self._record_mic_frame(mono)
                            detector.process(mono)
                finally:
                    self.wake_word_active = False
                    self._mic_released.set()
        except Exception as exc:  # no microphone / PortAudio error -> hotkey-only mode
            log.warning("Wake-word listening stopped: %s", exc)
        finally:
            self.wake_word_active = False
            self._mic_released.set()
