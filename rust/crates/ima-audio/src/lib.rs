//! Audio & speech-processing engine for IMA v3.
//!
//! Covers PCM16/WAV framing, RMS/dBFS metering, normalization, Whisper text
//! cleaning + WAV decoding/resampling, and streaming speech filtering.

pub mod recorder;
pub mod ring_buffer;
pub mod speech_filter;
pub mod stt;
