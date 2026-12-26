"""Local offline TTS with instant barge-in.

Backend chain (first usable wins, failures fall through): ``kokoro-onnx`` ->
``piper-tts`` -> Windows SAPI -> silent no-op (headless CI / no audio device).

``stop()`` never blocks: it sets a per-utterance ``threading.Event`` that every
backend polls at <=20 ms granularity and fires a backend ``stop()`` hook (e.g.
``sounddevice.stop()``) so audio is cut well inside the 50 ms barge-in budget.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import logging
import queue
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

from ima.audio.tts_backends.chatterbox import (
    _CHATTERBOX_PROSODY_DELTAS,
    ChatterboxBackend,
    _chatterbox_inprocess_available,
    _chatterbox_worker_script,
    _find_chatterbox_worker_python,
    _log_chatterbox_unavailable,
    _resolve_chatterbox_device,
)
from ima.audio.tts_backends.cloud import EdgeNeuralBackend, GeminiTTSBackend
from ima.audio.tts_backends.common import (
    BackendFactory,
    SpeechProsody,
    TTSBackend,
    _edge_rate_str,
    _first_audio_tls,
    _inter_chunk_gap_seconds,
    _model_dir,
    _parse_pcm_sample_rate,
    _play_pcm,
    _SENTENCE_SPLIT,
    _split_sentences,
    _stream_pcm_chunks,
    _to_float32_mono,
    _trim_pcm_silence,
    _wrap_first_audio,
    infer_speech_style,
)
from ima.audio.tts_backends.local_light import (
    _FEMALE_SAPI_MARKERS,
    _KOKORO_DASH_RE,
    _KOKORO_ELLIPSIS_RE,
    _KOKORO_MOOD_BLEND,
    _KOKORO_MULTISPACE_RE,
    KokoroBackend,
    PiperBackend,
    PocketTTSBackend,
    SapiBackend,
    _pick_female_sapi_voice,
    _prepare_kokoro_text,
    _sd_stop,
)

log = logging.getLogger(__name__)


def _pocket_factory(*, voice: str = "alba") -> TTSBackend | None:
    return PocketTTSBackend(voice=voice)


def _chatterbox_factory(
    *,
    variant: str = "standard",
    voice_prompt: str = "",
    device: str = "auto",
    exaggeration: float = 0.5,
    cfg_weight: float = 0.5,
) -> TTSBackend | None:
    if _chatterbox_inprocess_available():
        try:
            if (variant or "standard").strip().lower() == "turbo":
                import chatterbox.tts_turbo  # noqa: F401
            else:
                import chatterbox.tts  # noqa: F401
        except Exception as exc:
            _log_chatterbox_unavailable(exc)
            return None
        return ChatterboxBackend(
            variant=variant,
            voice_prompt=voice_prompt,
            device=device,
            exaggeration=exaggeration,
            cfg_weight=cfg_weight,
        )
    worker_py = _find_chatterbox_worker_python()
    if worker_py is not None:
        return ChatterboxBackend(
            variant=variant,
            voice_prompt=voice_prompt,
            device=device,
            exaggeration=exaggeration,
            cfg_weight=cfg_weight,
            worker_python=worker_py,
        )
    _log_chatterbox_unavailable()
    return None


def _gemini_tts_factory(
    *,
    api_key: str,
    model: str = "gemini-3.8-flash-lite-tts",
    voice: str = "Aoede",
) -> TTSBackend | None:
    cleaned = (api_key or "").strip()
    if not cleaned:
        return None
    return GeminiTTSBackend(cleaned, model=model, voice=voice)


def _edge_factory(*, voice: str = "en-US-AvaMultilingualNeural", speed: float = 1.0) -> TTSBackend | None:
    return EdgeNeuralBackend(voice=voice, speed=speed)


def _kokoro_factory(
    *,
    model_dir: Path | None = None,
    voice: str = "af_heart",
    speed: float = 1.0,
) -> TTSBackend | None:
    root = model_dir if model_dir is not None else _model_dir()
    if not root.is_dir():
        return None
    preferred_model = root / "kokoro-v1.0.onnx"
    if preferred_model.is_file():
        model_path = preferred_model
    else:
        models = sorted(root.glob("kokoro*.onnx"))
        if not models:
            return None
        model_path = models[-1]

    preferred_voices = root / "voices-v1.0.bin"
    if preferred_voices.is_file():
        voices_path = preferred_voices
    else:
        voices = sorted([*root.glob("voices*.bin"), *root.glob("voices*.json")])
        if not voices:
            return None
        voices_path = voices[-1]

    return KokoroBackend(model_path, voices_path, voice=voice, speed=speed)


def _piper_factory(*, model_dir: Path | None = None) -> TTSBackend | None:
    root = (model_dir if model_dir is not None else _model_dir()) / "piper"
    models = sorted(root.glob("*.onnx")) if root.is_dir() else []
    return PiperBackend(models[0]) if models else None


def _sapi_factory() -> TTSBackend | None:
    return SapiBackend()


class SpeechStream:
    """Real-time progressive speech handle bound to a single ``LocalTTS`` utterance."""

    def __init__(
        self,
        tts: "LocalTTS",
        event: threading.Event,
        *,
        active: bool = True,
        on_first_audio: Callable[[], None] | None = None,
    ) -> None:
        self._tts = tts
        self._event = event
        self._active = active
        self._on_first_audio = _wrap_first_audio(on_first_audio)
        self._text_queue: queue.Queue[str | None] = queue.Queue()
        self._closed = not active
        self._state_lock = threading.Lock()
        self._waited = False

    def push(self, text: str) -> None:
        """Enqueue a clean prose chunk for immediate pipelined synthesis and playback."""
        cleaned = (text or "").strip()
        if not self._active or not cleaned or self._event.is_set():
            return
        with self._state_lock:
            if self._closed:
                return
        self._text_queue.put(cleaned)

    def finish(self) -> None:
        """Signal that no more text chunks will be pushed; playback drains cleanly."""
        if not self._active:
            return
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._text_queue.put(None)

    def abort(self) -> None:
        """Immediately stop active audio playback and discard queued text."""
        if not self._active:
            return
        with self._state_lock:
            self._closed = True
        self._event.set()
        self._tts._stop_event_if_current(self._event)
        self._text_queue.put(None)

    async def wait(self) -> None:
        """Await stream completion or barge-in cancellation."""
        if not self._active:
            return
        try:
            await asyncio.to_thread(self._tts._run_stream_blocking, self)
        except asyncio.CancelledError:
            self.abort()
            raise
        finally:
            with self._state_lock:
                already_waited = self._waited
                self._waited = True
            if not already_waited:
                self._tts._finish_utterance(self._event)


class LocalTTS:
    """Speak already-filtered prose; ``stop()`` is the instant barge-in switch."""

    def __init__(
        self,
        enabled: bool = True,
        backends: Sequence[TTSBackend | BackendFactory] | None = None,
        *,
        voice: str = "af_heart",
        pocket_voice: str = "alba",
        edge_voice: str = "en-US-AvaMultilingualNeural",
        speed: float = 1.0,
        model_dir: Path | None = None,
        provider: str = "auto",
        allow_cloud_tts: bool = True,
        egress_policy: Any | None = None,
        gemini_api_key: str = "",
        gemini_tts_model: str = "gemini-3.8-flash-lite-tts",
        gemini_tts_voice: str = "Aoede",
        chatterbox_variant: str = "standard",
        chatterbox_voice_prompt: str = "",
        chatterbox_device: str = "auto",
        chatterbox_exaggeration: float = 0.5,
        chatterbox_cfg_weight: float = 0.5,
    ) -> None:
        self.enabled = enabled
        self._voice = voice
        self._pocket_voice = pocket_voice
        self._edge_voice = edge_voice
        self._speed = speed
        self._model_dir = model_dir
        self._provider = provider
        self._allow_cloud_tts = bool(allow_cloud_tts)
        self._egress_policy = egress_policy
        self._gemini_api_key = (gemini_api_key or "").strip()
        self._gemini_tts_model = (gemini_tts_model or "gemini-3.8-flash-lite-tts").strip()
        self._gemini_tts_voice = (gemini_tts_voice or "Aoede").strip()
        self._chatterbox_variant = (chatterbox_variant or "standard").strip().lower() or "standard"
        self._chatterbox_voice_prompt = (chatterbox_voice_prompt or "").strip()
        self._chatterbox_device = (chatterbox_device or "auto").strip().lower() or "auto"
        self._chatterbox_exaggeration = float(chatterbox_exaggeration)
        self._chatterbox_cfg_weight = float(chatterbox_cfg_weight)
        self._custom_backends = backends is not None
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._current_event: threading.Event | None = None
        self._active_backend: TTSBackend | None = None
        self._wake_queues: list[tuple[threading.Event, queue.Queue[Any], Any]] = []
        self._speaking = 0
        self._dead: set[int] = set()
        self._prewarm_started = False
        self._name = "unresolved"
        if backends is not None:
            self._chain: list[TTSBackend | BackendFactory] = list(backends)
        else:
            self._chain = self._build_default_chain()

    def _cloud_tts_permitted(self) -> bool:
        if (self._provider or "auto").strip().lower() == "local":
            return False
        if not self._allow_cloud_tts:
            return False
        if self._egress_policy is not None and hasattr(self._egress_policy, "can_use_cloud_tts"):
            return bool(self._egress_policy.can_use_cloud_tts())
        return True

    def _build_default_chain(self) -> list[TTSBackend | BackendFactory]:
        provider_norm = (self._provider or "auto").strip().lower()
        cloud_ok = self._cloud_tts_permitted()

        voice = self._voice
        pocket_voice = self._pocket_voice
        speed = self._speed
        model_dir = self._model_dir
        edge_voice = self._edge_voice
        api_key = self._gemini_api_key
        g_model = self._gemini_tts_model
        g_voice = self._gemini_tts_voice
        cb_variant = self._chatterbox_variant
        cb_prompt = self._chatterbox_voice_prompt
        cb_device = self._chatterbox_device
        cb_exag = self._chatterbox_exaggeration
        cb_cfg = self._chatterbox_cfg_weight

        chatterbox_fn: BackendFactory = lambda: _chatterbox_factory(
            variant=cb_variant,
            voice_prompt=cb_prompt,
            device=cb_device,
            exaggeration=cb_exag,
            cfg_weight=cb_cfg,
        )
        pocket_fn: BackendFactory = lambda: _pocket_factory(voice=pocket_voice)
        kokoro_fn: BackendFactory = lambda: _kokoro_factory(model_dir=model_dir, voice=voice, speed=speed)
        edge_fn: BackendFactory = lambda: _edge_factory(voice=edge_voice, speed=speed)
        gemini_fn: BackendFactory = lambda: _gemini_tts_factory(api_key=api_key, model=g_model, voice=g_voice)
        piper_fn: BackendFactory = lambda: _piper_factory(model_dir=model_dir)

        if provider_norm in ("edge", "gemini") and not cloud_ok:
            policy_state = (
                "blocked"
                if self._egress_policy is not None
                and hasattr(self._egress_policy, "can_use_cloud_tts")
                and not self._egress_policy.can_use_cloud_tts()
                else "allowed"
            )
            log.warning(
                "TTS provider %r requested but skipped because cloud TTS is disabled by privacy settings "
                "(allow_cloud_tts=%s, egress_policy=%s); falling back to local TTS.",
                provider_norm,
                self._allow_cloud_tts,
                policy_state,
            )

        chain: list[TTSBackend | BackendFactory] = []
        if provider_norm == "chatterbox":
            chain.extend([chatterbox_fn, pocket_fn, kokoro_fn])
            if cloud_ok:
                chain.append(edge_fn)
        elif provider_norm == "gemini" and cloud_ok and api_key:
            chain.extend([gemini_fn, pocket_fn, kokoro_fn, edge_fn])
        elif provider_norm == "edge" and cloud_ok:
            chain.extend([edge_fn, pocket_fn, kokoro_fn])
        elif provider_norm == "kokoro":
            chain.extend([kokoro_fn, pocket_fn])
            if cloud_ok:
                chain.append(edge_fn)
        elif provider_norm == "local" or not cloud_ok:
            chain.extend([pocket_fn, kokoro_fn])
        else:
            # Default ("auto" / "pocket"): expressive streaming CPU Pocket TTS first
            # (0 GPU, 0 API quota), falling back to Kokoro -> Edge -> Piper -> SAPI.
            chain.extend([pocket_fn, kokoro_fn])
            if cloud_ok:
                chain.append(edge_fn)

        chain.extend([piper_fn, _sapi_factory])
        return chain

    def set_allow_cloud_tts(self, allow: bool) -> None:
        """Enable or disable cloud TTS backend dynamically when using the default chain."""
        self._allow_cloud_tts = bool(allow)
        self._refresh_chain_if_default()

    def set_egress_policy(self, policy: Any | None) -> None:
        """Apply an updated EgressPolicy dynamically when using the default chain."""
        self._egress_policy = policy
        self._refresh_chain_if_default()

    def configure_voice(
        self,
        *,
        provider: str | None = None,
        pocket_voice: str | None = None,
        voice: str | None = None,
        edge_voice: str | None = None,
        chatterbox_variant: str | None = None,
        chatterbox_voice_prompt: str | None = None,
        chatterbox_device: str | None = None,
        chatterbox_exaggeration: float | None = None,
        chatterbox_cfg_weight: float | None = None,
    ) -> None:
        """Update TTS provider or voice live and refresh the default backend chain."""
        changed = False
        close_old = False
        if provider is not None:
            norm_provider = provider.strip() or "auto"
            if norm_provider != self._provider:
                self._provider = norm_provider
                changed = True
                close_old = True
        if pocket_voice is not None:
            norm_pocket = pocket_voice.strip() or "alba"
            if norm_pocket != self._pocket_voice:
                self._pocket_voice = norm_pocket
                changed = True
        if voice is not None:
            norm_voice = voice.strip() or "af_heart"
            if norm_voice != self._voice:
                self._voice = norm_voice
                changed = True
        if edge_voice is not None:
            norm_edge = edge_voice.strip()
            if norm_edge and norm_edge != self._edge_voice:
                self._edge_voice = norm_edge
                changed = True
        if chatterbox_variant is not None:
            norm_variant = chatterbox_variant.strip().lower() or "standard"
            if norm_variant != self._chatterbox_variant:
                self._chatterbox_variant = norm_variant
                changed = True
                close_old = True
        if chatterbox_voice_prompt is not None:
            norm_prompt = chatterbox_voice_prompt.strip()
            if norm_prompt != self._chatterbox_voice_prompt:
                self._chatterbox_voice_prompt = norm_prompt
                changed = True
        if chatterbox_device is not None:
            norm_device = chatterbox_device.strip().lower() or "auto"
            if norm_device != self._chatterbox_device:
                self._chatterbox_device = norm_device
                changed = True
                close_old = True
        if chatterbox_exaggeration is not None:
            norm_exag = float(chatterbox_exaggeration)
            if norm_exag != self._chatterbox_exaggeration:
                self._chatterbox_exaggeration = norm_exag
                changed = True
        if chatterbox_cfg_weight is not None:
            norm_cfg = float(chatterbox_cfg_weight)
            if norm_cfg != self._chatterbox_cfg_weight:
                self._chatterbox_cfg_weight = norm_cfg
                changed = True
        if changed:
            old_chain = list(self._chain) if close_old and not self._custom_backends else []
            self.stop()
            self._refresh_chain_if_default()
            for item in old_chain:
                close_fn = getattr(item, "close", None)
                if not callable(item) and callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    def _refresh_chain_if_default(self) -> None:
        if self._custom_backends:
            return
        if not self._cloud_tts_permitted():
            self.stop()
        with self._lock:
            self._chain = self._build_default_chain()
            self._dead.clear()
            self._active_backend = None
            self._prewarm_started = False
            self._name = "unresolved"

    def prewarm(self) -> None:
        """Warm up the primary TTS backend in the background so first speech starts fast."""
        if not self.enabled or self._custom_backends:
            return
        with self._lock:
            if self._prewarm_started:
                return
            self._prewarm_started = True

        def _warm() -> None:
            try:
                resolved = self._next_backend(0)
                if resolved is not None:
                    backend = resolved[1]
                    warmup_fn = getattr(backend, "warmup", None)
                    if callable(warmup_fn):
                        warmup_fn()
                    log.debug("Pre-warmed TTS backend: %s", backend.name)
            except Exception as exc:
                log.debug("TTS prewarm skipped/failed cleanly: %s", exc)

        threading.Thread(target=_warm, name="ima-tts-prewarm", daemon=True).start()

    def close(self) -> None:
        """Release any resolved backend resources (e.g. persistent GPU TTS workers)."""
        with self._lock:
            items = list(self._chain)
        for item in items:
            close_fn = getattr(item, "close", None)
            if not callable(item) and callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    # ------------------------------------------------------------------ public
    @property
    def backend_name(self) -> str:
        return self._name

    @property
    def is_speaking(self) -> bool:
        return self._speaking > 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.stop()

    def open_stream(self, on_first_audio: Callable[[], None] | None = None) -> SpeechStream:
        """Open a progressive speech stream (cancelling any currently speaking utterance)."""
        if not self.enabled:
            ev = threading.Event()
            ev.set()
            return SpeechStream(self, ev, active=False, on_first_audio=on_first_audio)
        event = threading.Event()
        with self._lock:
            previous, hook = self._current_event, self._hook_if_speaking()
            self._current_event = event
            self._speaking += 1
        if previous is not None:
            previous.set()
            self._wake_queues_for(previous)
            if hook:
                hook()
        return SpeechStream(self, event, active=True, on_first_audio=on_first_audio)

    async def speak(self, text: str, on_first_audio: Callable[[], None] | None = None) -> None:
        """Speak ``text`` (interrupting any current utterance); returns when done or stopped."""
        if not self.enabled or not text or not text.strip():
            return
        once_cb = _wrap_first_audio(on_first_audio)
        event = threading.Event()
        with self._lock:
            previous, hook = self._current_event, self._hook_if_speaking()
            self._current_event = event
            self._speaking += 1
        if previous is not None:
            previous.set()
            self._wake_queues_for(previous)
            if hook:
                hook()
        try:
            await asyncio.to_thread(self._speak_blocking, text.strip(), event, on_first_audio=once_cb)
        except asyncio.CancelledError:
            event.set()
            self._wake_queues_for(event)
            with self._lock:
                hook = self._active_backend.stop if self._active_backend is not None else None
            if hook is not None:
                hook()
            raise
        finally:
            self._finish_utterance(event)

    def stop(self) -> None:
        """Instant barge-in (Esc / orb tap / F12 / 'Hey IMA'). Safe from any thread."""
        with self._lock:
            event, hook = self._current_event, self._hook_if_speaking()
        if event is not None:
            event.set()
            self._wake_queues_for(event)
            if hook:
                hook()

    # ------------------------------------------------------------------ internals
    def _register_wake_queue(self, event: threading.Event, q: queue.Queue[Any], sentinel: Any) -> None:
        with self._lock:
            self._wake_queues.append((event, q, sentinel))
        if event.is_set():
            self._push_wake_sentinel(q, sentinel)

    def _unregister_wake_queue(self, q: queue.Queue[Any]) -> None:
        with self._lock:
            self._wake_queues = [entry for entry in self._wake_queues if entry[1] is not q]

    @staticmethod
    def _push_wake_sentinel(q: queue.Queue[Any], sentinel: Any) -> None:
        try:
            q.put_nowait(sentinel)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(sentinel)
            except queue.Full:
                pass

    def _wake_queues_for(self, event: threading.Event) -> None:
        with self._lock:
            targets = [(q, sentinel) for ev, q, sentinel in self._wake_queues if ev is event]
        for q, sentinel in targets:
            self._push_wake_sentinel(q, sentinel)

    def _finish_utterance(self, event: threading.Event) -> None:
        with self._lock:
            self._speaking = max(0, self._speaking - 1)
            if self._current_event is event:
                self._current_event = None
            self._wake_queues = [entry for entry in self._wake_queues if entry[0] is not event]

    def _stop_event_if_current(self, event: threading.Event) -> None:
        self._wake_queues_for(event)
        with self._lock:
            hook = self._active_backend.stop if self._active_backend is not None and self._current_event is event else None
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def _hook_if_speaking(self) -> Callable[[], None] | None:
        backend = self._active_backend
        return backend.stop if backend is not None and self._speaking > 0 else None

    def _next_backend(self, start_index: int = 0) -> tuple[int, TTSBackend] | None:
        for index in range(start_index, len(self._chain)):
            with self._lock:
                if index in self._dead:
                    continue
                backend = self._resolve(index)
                if backend is None:
                    self._dead.add(index)
                    continue
                self._active_backend = backend
                self._name = backend.name
                return index, backend
        with self._lock:
            self._active_backend = None
            self._name = "none"
        return None

    def _resolve(self, index: int) -> TTSBackend | None:
        item = self._chain[index]
        if hasattr(item, "speak"):
            return item  # type: ignore[return-value]
        try:
            backend = item()  # type: ignore[operator]
        except Exception as exc:
            log.info("TTS backend factory %r unavailable: %s", getattr(item, "__name__", item), exc)
            return None
        if backend is not None:
            self._chain[index] = backend  # cache the loaded engine
        return backend

    @staticmethod
    def _poll_text_chunk(q: queue.Queue[str | None], event: threading.Event) -> str | None:
        if event.is_set():
            return None
        item = q.get()
        if event.is_set():
            return None
        return item

    @staticmethod
    def _synthesize_with_backend(
        backend: TTSBackend,
        text: str,
        event: threading.Event,
        loop_holder: list[asyncio.AbstractEventLoop | None],
    ) -> tuple[Any, int] | None:
        synth = getattr(backend, "synthesize_pcm")
        try:
            sig = inspect.signature(synth)
            accepts_loop = "loop" in sig.parameters
        except (TypeError, ValueError):
            accepts_loop = False
        if accepts_loop:
            if loop_holder[0] is None:
                loop_holder[0] = asyncio.new_event_loop()
            return synth(text, event, loop=loop_holder[0])
        return synth(text, event)

    def _run_stream_blocking(self, stream: SpeechStream) -> None:
        import numpy as np

        event = stream._event
        self._register_wake_queue(event, stream._text_queue, None)
        try:
            with self._play_lock:
                first_chunk = self._poll_text_chunk(stream._text_queue, event)
                if first_chunk is None or event.is_set():
                    return

                first_resolved = self._next_backend(0)
                if first_resolved is None:
                    return
                idx, backend = first_resolved

                has_stream_pcm = callable(getattr(backend, "stream_pcm", None))
                has_synth_pcm = callable(getattr(backend, "synthesize_pcm", None))
                if has_stream_pcm or has_synth_pcm:
                    pcm_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=16)
                    self._register_wake_queue(event, pcm_queue, ("done",))

                    def _put_pcm(item: tuple[Any, ...], *, ignore_event: bool = False) -> bool:
                        if ignore_event:
                            self._push_wake_sentinel(pcm_queue, item)
                            return True
                        while not event.is_set():
                            try:
                                pcm_queue.put(item, timeout=0.05)
                                return True
                            except queue.Full:
                                continue
                        return False

                    def _producer() -> None:
                        loop_holder: list[asyncio.AbstractEventLoop | None] = [None]
                        cur_idx, cur_backend = idx, backend
                        pending_text: str | None = first_chunk
                        try:
                            while not event.is_set():
                                if pending_text is not None:
                                    chunk_text = pending_text
                                    pending_text = None
                                else:
                                    nxt_chunk = self._poll_text_chunk(stream._text_queue, event)
                                    if nxt_chunk is None or event.is_set():
                                        break
                                    chunk_text = nxt_chunk

                                while not event.is_set():
                                    if callable(getattr(cur_backend, "stream_pcm", None)):
                                        yielded_any = False
                                        try:
                                            for sub_samples, rate in cur_backend.stream_pcm(chunk_text, event):
                                                if event.is_set():
                                                    break
                                                arr = _to_float32_mono(sub_samples)
                                                if arr.size == 0:
                                                    continue
                                                is_first = not yielded_any
                                                yielded_any = True
                                                _put_pcm(("pcm_sub", arr, int(rate), chunk_text, is_first))
                                            break
                                        except Exception:
                                            if yielded_any:
                                                log.exception(
                                                    "TTS backend %s failed mid-sentence; continuing to next backend",
                                                    cur_backend.name,
                                                )
                                                nxt_backend = self._next_backend(cur_idx + 1)
                                                if nxt_backend is not None:
                                                    cur_idx, cur_backend = nxt_backend
                                                break
                                            log.exception("TTS backend %s failed during stream; trying next", cur_backend.name)
                                            nxt_backend = self._next_backend(cur_idx + 1)
                                            if nxt_backend is None:
                                                return
                                            cur_idx, cur_backend = nxt_backend
                                    elif callable(getattr(cur_backend, "synthesize_pcm", None)):
                                        try:
                                            res = self._synthesize_with_backend(cur_backend, chunk_text, event, loop_holder)
                                            if res is not None and not event.is_set():
                                                samples, rate = res
                                                if getattr(cur_backend, "_trims_silence", False):
                                                    trimmed = _to_float32_mono(samples)
                                                else:
                                                    trimmed = _trim_pcm_silence(samples, int(rate))
                                                if len(trimmed) > 0:
                                                    _put_pcm(("pcm", trimmed, int(rate), chunk_text))
                                            elif res is None and not event.is_set() and getattr(cur_backend, "_worker_failed", False):
                                                nxt_backend = self._next_backend(cur_idx + 1)
                                                if nxt_backend is None:
                                                    return
                                                cur_idx, cur_backend = nxt_backend
                                                continue
                                            break
                                        except Exception:
                                            log.exception("TTS backend %s failed during stream; trying next", cur_backend.name)
                                            nxt_backend = self._next_backend(cur_idx + 1)
                                            if nxt_backend is None:
                                                return
                                            cur_idx, cur_backend = nxt_backend
                                    else:
                                        _put_pcm(("direct", cur_idx, cur_backend, chunk_text))
                                        break
                        finally:
                            try:
                                if loop_holder[0] is not None:
                                    loop_holder[0].close()
                            finally:
                                _put_pcm(("done",), ignore_event=True)

                    prod = threading.Thread(target=_producer, name="ima-tts-stream-pre", daemon=True)
                    prod.start()

                    pending_item: tuple[Any, ...] | None = None
                    try:
                        while not event.is_set():
                            if pending_item is not None:
                                item = pending_item
                                pending_item = None
                            else:
                                item = pcm_queue.get()

                            kind = item[0]
                            if kind == "done" or event.is_set():
                                break
                            if kind == "direct":
                                d_idx, d_backend, d_text = int(item[1]), item[2], str(item[3])
                                while not event.is_set():
                                    try:
                                        if stream._on_first_audio is not None:
                                            stream._on_first_audio()
                                        d_backend.speak(d_text, event)
                                        break
                                    except Exception:
                                        log.exception("TTS backend %s failed; trying next", d_backend.name)
                                        nxt = self._next_backend(d_idx + 1)
                                        if nxt is None:
                                            break
                                        d_idx, d_backend = nxt
                                continue

                            if kind in ("pcm", "pcm_sub"):
                                target_rate = int(item[2])
                                first_pcm = item[1]
                                first_text = str(item[3])

                                def _iter_same_rate():
                                    nonlocal pending_item
                                    yield first_pcm
                                    last_text = first_text
                                    while not event.is_set():
                                        nxt_item = pcm_queue.get()
                                        if event.is_set():
                                            break
                                        nxt_kind = nxt_item[0]
                                        if nxt_kind not in ("pcm", "pcm_sub") or int(nxt_item[2]) != target_rate:
                                            pending_item = nxt_item
                                            break
                                        needs_gap = nxt_kind == "pcm" or (nxt_kind == "pcm_sub" and bool(nxt_item[4]))
                                        if needs_gap:
                                            gap_s = _inter_chunk_gap_seconds(last_text)
                                            yield np.zeros(max(1, int(round(target_rate * gap_s))), dtype=np.float32)
                                            last_text = str(nxt_item[3])
                                        yield nxt_item[1]

                                try:
                                    if stream._on_first_audio is not None:
                                        _stream_pcm_chunks(
                                            _iter_same_rate(),
                                            target_rate,
                                            event,
                                            on_first_audio=stream._on_first_audio,
                                        )
                                    else:
                                        _stream_pcm_chunks(_iter_same_rate(), target_rate, event)
                                except Exception as exc:
                                    log.warning("Audio output playback error: %s", exc)
                                    return
                    finally:
                        self._unregister_wake_queue(pcm_queue)
                        prod.join(timeout=1.0)
                    return

                # Fallback for non-PCM backends (Piper, SAPI, test fakes)
                cur_idx, cur_backend = idx, backend
                chunk_text: str | None = first_chunk
                while chunk_text is not None and not event.is_set():
                    while not event.is_set():
                        try:
                            if stream._on_first_audio is not None:
                                stream._on_first_audio()
                            cur_backend.speak(chunk_text, event)
                            break
                        except Exception:
                            log.exception("TTS backend %s failed; trying next", cur_backend.name)
                            nxt = self._next_backend(cur_idx + 1)
                            if nxt is None:
                                return
                            cur_idx, cur_backend = nxt
                    chunk_text = self._poll_text_chunk(stream._text_queue, event)
        finally:
            self._unregister_wake_queue(stream._text_queue)

    def _speak_blocking(
        self,
        text: str,
        event: threading.Event,
        *,
        on_first_audio: Callable[[], None] | None = None,
    ) -> None:
        with self._play_lock:
            for index in range(len(self._chain)):
                if event.is_set():
                    return
                with self._lock:
                    if index in self._dead:
                        continue
                    backend = self._resolve(index)
                    if backend is None:
                        self._dead.add(index)
                        continue
                    self._active_backend = backend
                    self._name = backend.name
                uses_pcm_stream = (
                    callable(getattr(backend, "stream_pcm", None))
                    or callable(getattr(backend, "synthesize_pcm", None))
                    or isinstance(backend, PiperBackend)
                )
                prev_cb = getattr(_first_audio_tls, "callback", None)
                try:
                    if on_first_audio is not None:
                        if uses_pcm_stream:
                            _first_audio_tls.callback = on_first_audio
                        else:
                            on_first_audio()
                    backend.speak(text, event)
                    return
                except Exception:
                    log.exception("TTS backend %s failed; trying next", backend.name)
                finally:
                    if on_first_audio is not None and uses_pcm_stream:
                        if prev_cb is None:
                            if hasattr(_first_audio_tls, "callback"):
                                delattr(_first_audio_tls, "callback")
                        else:
                            _first_audio_tls.callback = prev_cb
            with self._lock:
                self._active_backend = None
                self._name = "none"
