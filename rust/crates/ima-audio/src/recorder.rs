//! PCM16/WAV framing, RMS/dBFS metering, and peak normalization matching `ima/audio/recorder.py`.

pub const DEFAULT_SAMPLE_RATE: u32 = 16_000;

/// Build a canonical RIFF/WAVE header around raw little-endian 16-bit PCM bytes.
pub fn pcm16_to_wav(pcm: &[u8], sample_rate: u32, channels: u16) -> Vec<u8> {
    let sample_width: u16 = 2;
    let block_align = channels.saturating_mul(sample_width);
    let byte_rate = sample_rate.saturating_mul(block_align as u32);
    let data_len = pcm.len() as u32;
    let riff_len = 36u32.saturating_add(data_len);

    let mut out = Vec::with_capacity(44 + pcm.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&riff_len.to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes()); // PCM fmt chunk size
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM format tag
    out.extend_from_slice(&channels.to_le_bytes());
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&block_align.to_le_bytes());
    out.extend_from_slice(&(sample_width * 8).to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len.to_le_bytes());
    out.extend_from_slice(pcm);
    out
}

/// Normalised RMS amplitude in `[0.0, 1.0]` for signed 16-bit PCM samples.
pub fn rms_level(samples: &[i16]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f64 = samples
        .iter()
        .map(|&s| {
            let v = s as f64 / 32768.0;
            v * v
        })
        .sum();
    (sum_sq / samples.len() as f64).sqrt()
}

/// RMS level in dBFS (`-120.0` for silence).
pub fn rms_dbfs(samples: &[i16]) -> f64 {
    let level = rms_level(samples);
    if level <= 0.0 {
        -120.0
    } else {
        20.0 * level.log10()
    }
}

/// Peak-normalize quiet 16-bit PCM speech without boosting silence/noise floor.
pub fn normalize_pcm16(samples: &[i16], target_peak: f32, max_gain: f32, min_peak: f32) -> Vec<i16> {
    if samples.is_empty() {
        return Vec::new();
    }
    let mut peak = 0.0_f32;
    for &s in samples {
        let a = (s as f32 / 32768.0).abs();
        if a > peak {
            peak = a;
        }
    }
    if peak < min_peak || peak >= target_peak {
        return samples.to_vec();
    }
    let gain = (target_peak / peak).min(max_gain);
    samples
        .iter()
        .map(|&s| {
            let v = ((s as f32 / 32768.0) * gain).clamp(-1.0, 1.0);
            (v * 32767.0) as i16
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wav_header_and_rms_and_normalize() {
        let pcm = vec![0u8; 64];
        let wav = pcm16_to_wav(&pcm, 16_000, 1);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(wav.len(), 44 + 64);

        assert_eq!(rms_level(&[]), 0.0);
        assert_eq!(rms_dbfs(&[0, 0, 0]), -120.0);

        let quiet = vec![1000i16, -1000i16, 500i16];
        let boosted = normalize_pcm16(&quiet, 0.85, 12.0, 0.0015);
        assert!(boosted[0] > 10_000);
        assert_eq!(normalize_pcm16(&[10, -10], 0.85, 12.0, 0.0015), vec![10, -10]);
    }
}
