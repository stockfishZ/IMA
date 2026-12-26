"""Offline local speech-to-text using sherpa-onnx Whisper INT8 models.

Uses ``sherpa_onnx.OfflineRecognizer.from_whisper`` with zero extra runtime
dependencies beyond ``sherpa-onnx`` and ``numpy`` (already installed for wake
word detection and audio capture).
"""

from __future__ import annotations

import io
import logging
import os
import re
import threading
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from ima.rust_bridge import rust_module

logger = logging.getLogger(__name__)

DEFAULT_STT_MODELS_DIR = Path("data/models/stt")
MODEL_SEARCH_ORDER = ("base.en", "tiny.en")

# Whisper emits these exact bracketed markers on near-silent clips.
_SILENCE_TOKEN_RE = re.compile(
    r"^\s*[\[(]\s*(?:blank[_\s]*audio|silence|no\s*speech|music|inaudible|applause)\s*[\])]\s*$",
    re.IGNORECASE,
)


def _default_num_threads() -> int:
    cpus = os.cpu_count() or 2
    return max(1, min(4, cpus // 2 if cpus >= 4 else cpus))


def _resolve_model_files(model_dir: Path) -> tuple[Path, Path, Path] | None:
    """Return ``(encoder, decoder, tokens)`` inside ``model_dir``, preferring INT8."""
    if not model_dir.is_dir():
        return None
    tokens_candidates = sorted(model_dir.glob("*-tokens.txt"))
    if not tokens_candidates:
        return None
    tokens = tokens_candidates[0]
    prefix = tokens.name[: -len("-tokens.txt")]

    enc_int8 = model_dir / f"{prefix}-encoder.int8.onnx"
    dec_int8 = model_dir / f"{prefix}-decoder.int8.onnx"
    if enc_int8.is_file() and dec_int8.is_file():
        return (enc_int8, dec_int8, tokens)

    enc_fp = model_dir / f"{prefix}-encoder.onnx"
    dec_fp = model_dir / f"{prefix}-decoder.onnx"
    if enc_fp.is_file() and dec_fp.is_file():
        return (enc_fp, dec_fp, tokens)
    return None


def discover_local_stt_model(
    models_root: str | Path = DEFAULT_STT_MODELS_DIR,
    preferred: str = "auto",
) -> tuple[str, Path, Path, Path] | None:
    """Locate an installed sherpa-onnx Whisper model directory.

    Returns ``(model_name, encoder_path, decoder_path, tokens_path)`` or ``None``.
    """
    root = Path(models_root)
    pref = (preferred or "auto").strip().lower()

    candidates: list[str] = []
    if pref and pref != "auto":
        candidates.append(pref)
    for name in MODEL_SEARCH_ORDER:
        if name not in candidates:
            candidates.append(name)

    for name in candidates:
        folder = root / (
            name if name.startswith("sherpa-onnx-whisper-") else f"sherpa-onnx-whisper-{name}"
        )
        resolved = _resolve_model_files(folder)
        if resolved is not None:
            short_name = (
                name[len("sherpa-onnx-whisper-") :]
                if name.startswith("sherpa-onnx-whisper-")
                else name
            )
            return (short_name, *resolved)

    # Also scan any other whisper folders in models_root as a final fallback.
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            if not folder.is_dir():
                continue
            resolved = _resolve_model_files(folder)
            if resolved is not None:
                short_name = folder.name.removeprefix("sherpa-onnx-whisper-")
                return (short_name, *resolved)
    return None


def decode_wav_to_float32(wav_bytes: bytes, target_sr: int = 16000) -> tuple[np.ndarray, int]:
    """Decode WAV bytes (mono or stereo, 16-bit PCM) into contiguous float32 in [-1, 1]."""
    if not wav_bytes:
        return np.zeros(0, dtype=np.float32), target_sr
    rs = rust_module()
    if rs is not None:
        arr, sr = rs.decode_wav_to_float32(bytes(wav_bytes), int(target_sr))
        return np.asarray(arr, dtype=np.float32), sr
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if not raw:
        return np.zeros(0, dtype=np.float32), target_sr

    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)

    if sr != target_sr and samples.size > 0:
        duration = samples.size / float(sr)
        out_len = max(1, int(round(duration * target_sr)))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)
        sr = target_sr

    return np.ascontiguousarray(samples, dtype=np.float32), sr


def clean_whisper_text(text: str) -> str:
    """Strip whitespace and reject empty/blank-audio hallucination tokens."""
    rs = rust_module()
    if rs is not None:
        return rs.clean_whisper_text(text or "")
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if _SILENCE_TOKEN_RE.match(cleaned):
        return ""
    return cleaned


class LocalSherpaSTT:
    """Lazy, thread-safe offline Whisper INT8 recognizer backed by sherpa-onnx."""

    def __init__(
        self,
        models_root: str | Path = DEFAULT_STT_MODELS_DIR,
        model_name: str = "auto",
        num_threads: int | None = None,
        language: str = "en",
        recognizer_factory: Callable[..., object] | None = None,
    ) -> None:
        self._models_root = Path(models_root)
        self._preferred_model = model_name or "auto"
        self._num_threads = int(num_threads) if num_threads and num_threads > 0 else _default_num_threads()
        self._language = language or "en"
        self._recognizer_factory = recognizer_factory
        self._lock = threading.Lock()
        self._recognizer: object | None = None
        self._active_model_name: str | None = None
        self._last_error: str = ""
        self._resolved = discover_local_stt_model(self._models_root, self._preferred_model)

    @property
    def active_model_name(self) -> str | None:
        if self._active_model_name is not None:
            return self._active_model_name
        return self._resolved[0] if self._resolved is not None else None

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def loaded(self) -> bool:
        return self._recognizer is not None

    def available(self) -> bool:
        """Return True if a compatible Whisper model and sherpa-onnx (or factory) exist."""
        if self._recognizer_factory is not None:
            return True
        if self._resolved is None:
            self._resolved = discover_local_stt_model(self._models_root, self._preferred_model)
        if self._resolved is None:
            return False
        try:
            import sherpa_onnx  # noqa: F401
            return True
        except Exception as exc:
            self._last_error = f"sherpa_onnx unavailable: {exc}"
            return False

    def configure(
        self,
        *,
        models_root: str | Path | None = None,
        model_name: str | None = None,
        num_threads: int | None = None,
    ) -> None:
        """Update model preferences; forces reload on next transcription if changed."""
        with self._lock:
            changed = False
            if models_root is not None and Path(models_root) != self._models_root:
                self._models_root = Path(models_root)
                changed = True
            if model_name is not None and (model_name or "auto") != self._preferred_model:
                self._preferred_model = model_name or "auto"
                changed = True
            if num_threads is not None:
                threads = int(num_threads) if num_threads > 0 else _default_num_threads()
                if threads != self._num_threads:
                    self._num_threads = threads
                    changed = True
            if changed:
                self._recognizer = None
                self._active_model_name = None
                self._last_error = ""
                self._resolved = discover_local_stt_model(self._models_root, self._preferred_model)

    def _ensure_loaded_locked(self) -> object:
        if self._recognizer is not None:
            return self._recognizer
        if self._recognizer_factory is not None:
            rec = self._recognizer_factory()
            self._recognizer = rec
            self._active_model_name = self._resolved[0] if self._resolved else self._preferred_model
            self._last_error = ""
            return rec

        resolved = self._resolved or discover_local_stt_model(
            self._models_root, self._preferred_model
        )
        if resolved is None:
            self._last_error = f"No sherpa-onnx Whisper model found under {self._models_root}"
            raise FileNotFoundError(self._last_error)
        self._resolved = resolved
        short_name, encoder, decoder, tokens = resolved

        import sherpa_onnx

        rec = sherpa_onnx.OfflineRecognizer.from_whisper(
            encoder=str(encoder),
            decoder=str(decoder),
            tokens=str(tokens),
            language=self._language,
            task="transcribe",
            num_threads=self._num_threads,
            provider="cpu",
            decoding_method="greedy_search",
        )
        self._recognizer = rec
        self._active_model_name = short_name
        self._last_error = ""
        logger.info(
            "Local STT loaded: sherpa-onnx whisper-%s (threads=%d)",
            short_name,
            self._num_threads,
        )
        return rec

    def prewarm(self) -> bool:
        """Eagerly load the Whisper model into memory (safe to run in a background thread)."""
        with self._lock:
            try:
                self._ensure_loaded_locked()
                return True
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("Local STT prewarm failed: %s", exc)
                return False

    def unload(self) -> None:
        with self._lock:
            self._recognizer = None

    def transcribe_pcm16(
        self,
        pcm16: np.ndarray | None = None,
        sample_rate: int = 16000,
        *,
        samples: np.ndarray | None = None,
    ) -> str:
        """Transcribe mono PCM16 or float32 samples directly without WAV encode/decode."""
        raw_input = pcm16 if pcm16 is not None else samples
        if raw_input is None:
            return ""
        arr = np.asarray(raw_input)
        if arr.size == 0:
            return ""
        if arr.dtype != np.float32:
            if np.issubdtype(arr.dtype, np.integer):
                arr = arr.astype(np.float32) * (1.0 / 32768.0)
            else:
                arr = arr.astype(np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        if sample_rate != 16000 and arr.size > 0:
            duration = arr.size / float(sample_rate)
            out_len = max(1, int(round(duration * 16000)))
            x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
            arr = np.interp(x_new, x_old, arr).astype(np.float32)
            sample_rate = 16000
        arr = np.ascontiguousarray(arr, dtype=np.float32)

        with self._lock:
            try:
                rec = self._ensure_loaded_locked()
                stream = rec.create_stream()
                stream.accept_waveform(sample_rate, arr)
                rec.decode_stream(stream)
                raw_text = getattr(getattr(stream, "result", None), "text", "")
                self._last_error = ""
                return clean_whisper_text(raw_text)
            except Exception as exc:
                self._last_error = str(exc)
                raise

    def transcribe_wav_bytes(self, wav_bytes: bytes) -> str:
        """Decode WAV bytes and transcribe synchronously."""
        samples, sr = decode_wav_to_float32(wav_bytes, target_sr=16000)
        if samples.size == 0:
            return ""
        return self.transcribe_pcm16(samples, sample_rate=sr)
