"""TTS backend implementations split by footprint and transport."""

from ima.audio.tts_backends.chatterbox import ChatterboxBackend
from ima.audio.tts_backends.cloud import EdgeNeuralBackend, GeminiTTSBackend
from ima.audio.tts_backends.common import (
    BackendFactory,
    SpeechProsody,
    TTSBackend,
    infer_speech_style,
)
from ima.audio.tts_backends.local_light import (
    KokoroBackend,
    PiperBackend,
    PocketTTSBackend,
    SapiBackend,
)

__all__ = [
    "BackendFactory",
    "ChatterboxBackend",
    "EdgeNeuralBackend",
    "GeminiTTSBackend",
    "KokoroBackend",
    "PiperBackend",
    "PocketTTSBackend",
    "SapiBackend",
    "SpeechProsody",
    "TTSBackend",
    "infer_speech_style",
]
