//! Whisper transcript cleanup and minimal WAV decoder/resampler matching `ima/audio/stt.py`.

use std::sync::OnceLock;

use regex::Regex;

fn silence_token_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*[\[(]\s*(?:blank[_\s]*audio|silence|no\s*speech|music|inaudible|applause)\s*[\])]\s*$",
        )
        .expect("valid silence regex")
    })
}

pub fn default_num_threads() -> usize {
    let cpus = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(2);
    let half = if cpus >= 4 { cpus / 2 } else { cpus };
    half.clamp(1, 4)
}

pub fn clean_whisper_text(text: &str) -> String {
    let cleaned = text.trim();
    if cleaned.is_empty() || silence_token_re().is_match(cleaned) {
        String::new()
    } else {
        cleaned.to_string()
    }
}

/// Decode RIFF/WAVE PCM (8/16/32-bit, mono or multi-channel) to mono `f32` and linearly resample.
pub fn decode_wav_to_float32(wav_bytes: &[u8], target_sr: u32) -> Result<(Vec<f32>, u32), String> {
    if wav_bytes.is_empty() {
        return Ok((Vec::new(), target_sr));
    }
    if wav_bytes.len() < 44 || &wav_bytes[0..4] != b"RIFF" || &wav_bytes[8..12] != b"WAVE" {
        return Err("Invalid WAV header".to_string());
    }

    let mut pos = 12usize;
    let mut channels: u16 = 0;
    let mut sample_rate: u32 = 0;
    let mut bits_per_sample: u16 = 0;
    let mut data: Option<&[u8]> = None;

    while pos + 8 <= wav_bytes.len() {
        let id = &wav_bytes[pos..pos + 4];
        let size = u32::from_le_bytes(wav_bytes[pos + 4..pos + 8].try_into().unwrap()) as usize;
        pos += 8;
        if pos + size > wav_bytes.len() {
            return Err("Truncated WAV chunk".to_string());
        }
        let chunk = &wav_bytes[pos..pos + size];
        if id == b"fmt " && chunk.len() >= 16 {
            channels = u16::from_le_bytes(chunk[2..4].try_into().unwrap());
            sample_rate = u32::from_le_bytes(chunk[4..8].try_into().unwrap());
            bits_per_sample = u16::from_le_bytes(chunk[14..16].try_into().unwrap());
        } else if id == b"data" {
            data = Some(chunk);
        }
        pos += size + (size & 1); // RIFF word alignment
    }

    let raw = data.ok_or_else(|| "WAV missing data chunk".to_string())?;
    if channels == 0 || sample_rate == 0 {
        return Err("WAV missing valid fmt chunk".to_string());
    }
    let sampwidth = (bits_per_sample / 8) as usize;
    let samples: Vec<f32> = match sampwidth {
        2 => raw
            .chunks_exact(2)
            .map(|c| i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0)
            .collect(),
        1 => raw.iter().map(|&b| (b as f32 - 128.0) / 128.0).collect(),
        4 => raw
            .chunks_exact(4)
            .map(|c| i32::from_le_bytes([c[0], c[1], c[2], c[3]]) as f32 / 2_147_483_648.0)
            .collect(),
        other => return Err(format!("Unsupported WAV sample width: {other} bytes")),
    };

    if samples.is_empty() {
        return Ok((Vec::new(), target_sr));
    }

    let mono: Vec<f32> = if channels > 1 {
        let ch = channels as usize;
        samples
            .chunks_exact(ch)
            .map(|frame| frame.iter().sum::<f32>() / ch as f32)
            .collect()
    } else {
        samples
    };

    if sample_rate == target_sr || mono.is_empty() {
        return Ok((mono, sample_rate));
    }

    let duration = mono.len() as f64 / sample_rate as f64;
    let out_len = ((duration * target_sr as f64).round_ties_even() as usize).max(1);
    let mut resampled = Vec::with_capacity(out_len);
    if mono.len() == 1 {
        resampled.resize(out_len, mono[0]);
    } else {
        let old_denom = mono.len() as f64;
        let new_denom = out_len as f64;
        for i in 0..out_len {
            let x = (i as f64 / new_denom) * old_denom;
            let idx = (x.floor() as usize).min(mono.len() - 1);
            let frac = (x - idx as f64) as f32;
            let next = (idx + 1).min(mono.len() - 1);
            resampled.push(mono[idx] * (1.0 - frac) + mono[next] * frac);
        }
    }
    Ok((resampled, target_sr))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::recorder::pcm16_to_wav;

    #[test]
    fn cleans_whisper_silence_tokens() {
        assert_eq!(clean_whisper_text("[BLANK_AUDIO]"), "");
        assert_eq!(clean_whisper_text("(blank audio)"), "");
        assert_eq!(clean_whisper_text("[silence]"), "");
        assert_eq!(clean_whisper_text("(Music)"), "");
        assert_eq!(clean_whisper_text("  Check R2.  "), "Check R2.");
    }

    #[test]
    fn decodes_and_resamples_stereo_wav() {
        let mut pcm = Vec::new();
        for _ in 0..800 {
            pcm.extend_from_slice(&16384i16.to_le_bytes()); // L
            pcm.extend_from_slice(&0i16.to_le_bytes()); // R
        }
        let wav = pcm16_to_wav(&pcm, 8_000, 2);
        let (out, sr) = decode_wav_to_float32(&wav, 16_000).unwrap();
        assert_eq!(sr, 16_000);
        assert_eq!(out.len(), 1_600);
        assert!((out[10] - 0.25).abs() < 1e-4);
    }
}
