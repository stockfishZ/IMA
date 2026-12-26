//! Thread-safe PCM16 audio ring buffer and zero-copy byte-slice RMS metering.
//!
//! Designed for wake-word pre-roll retention (default 2 seconds @ 16 kHz = 32,000
//! samples) and zero-allocation RMS metering directly over little-endian PCM16 bytes.

use std::sync::Mutex;

pub const DEFAULT_SAMPLE_RATE: u32 = 16_000;
pub const DEFAULT_CAPACITY_SAMPLES: usize = 32_000;

struct RingState {
    buf: Vec<i16>,
    write_pos: usize,
    len: usize,
}

/// Thread-safe fixed-capacity ring buffer storing signed 16-bit PCM samples.
pub struct AudioRingBuffer {
    capacity: usize,
    sample_rate: u32,
    inner: Mutex<RingState>,
}

impl Default for AudioRingBuffer {
    fn default() -> Self {
        Self::new(DEFAULT_CAPACITY_SAMPLES, DEFAULT_SAMPLE_RATE)
    }
}

impl AudioRingBuffer {
    /// Create a ring buffer holding up to `capacity_samples` samples at `sample_rate` Hz.
    pub fn new(capacity_samples: usize, sample_rate: u32) -> Self {
        let capacity = capacity_samples.max(1);
        let sample_rate = sample_rate.max(1);
        Self {
            capacity,
            sample_rate,
            inner: Mutex::new(RingState {
                buf: vec![0i16; capacity],
                write_pos: 0,
                len: 0,
            }),
        }
    }

    /// Maximum number of PCM16 samples retained before overwriting the oldest audio.
    pub fn capacity(&self) -> usize {
        self.capacity
    }

    /// Sample rate in Hz used to convert millisecond snapshots to sample counts.
    pub fn sample_rate(&self) -> u32 {
        self.sample_rate
    }

    /// Number of valid samples currently stored (`<= capacity()`).
    pub fn len(&self) -> usize {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).len
    }

    /// Whether the buffer currently holds zero samples.
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Clear all stored samples and zero the backing storage.
    pub fn clear(&self) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        state.buf.fill(0);
        state.write_pos = 0;
        state.len = 0;
    }

    /// Push signed 16-bit PCM samples, overwriting the oldest samples when full.
    pub fn push_samples(&self, samples: &[i16]) {
        if samples.is_empty() {
            return;
        }
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let cap = self.capacity;
        if samples.len() >= cap {
            let tail = &samples[samples.len() - cap..];
            state.buf[..cap].copy_from_slice(tail);
            state.write_pos = 0;
            state.len = cap;
            return;
        }

        let first = (cap - state.write_pos).min(samples.len());
        let wp = state.write_pos;
        state.buf[wp..wp + first].copy_from_slice(&samples[..first]);
        let rem = samples.len() - first;
        if rem > 0 {
            state.buf[..rem].copy_from_slice(&samples[first..]);
        }
        state.write_pos = (wp + samples.len()) % cap;
        state.len = (state.len + samples.len()).min(cap);
    }

    /// Push raw little-endian 16-bit PCM bytes directly without intermediate allocation.
    /// Any trailing odd byte is safely ignored.
    pub fn push_bytes(&self, pcm_bytes: &[u8]) {
        let total_samples = pcm_bytes.len() / 2;
        if total_samples == 0 {
            return;
        }
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let cap = self.capacity;

        if total_samples >= cap {
            let skip_bytes = (total_samples - cap) * 2;
            let tail_bytes = &pcm_bytes[skip_bytes..skip_bytes + cap * 2];
            for (dst, chunk) in state.buf.iter_mut().zip(tail_bytes.chunks_exact(2)) {
                *dst = i16::from_le_bytes([chunk[0], chunk[1]]);
            }
            state.write_pos = 0;
            state.len = cap;
            return;
        }

        let mut wp = state.write_pos;
        for chunk in pcm_bytes.chunks_exact(2) {
            state.buf[wp] = i16::from_le_bytes([chunk[0], chunk[1]]);
            wp += 1;
            if wp == cap {
                wp = 0;
            }
        }
        state.write_pos = wp;
        state.len = (state.len + total_samples).min(cap);
    }

    /// Return all stored samples in chronological order (oldest first).
    pub fn snapshot_all(&self) -> Vec<i16> {
        let state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        Self::extract_tail(&state, self.capacity, state.len)
    }

    /// Return up to the most recent `ms` milliseconds of audio in chronological order.
    pub fn snapshot_last_ms(&self, ms: u32) -> Vec<i16> {
        let wanted = ((ms as u64).saturating_mul(self.sample_rate as u64) / 1000) as usize;
        if wanted == 0 {
            return Vec::new();
        }
        let state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let count = wanted.min(state.len);
        Self::extract_tail(&state, self.capacity, count)
    }

    /// Return all stored samples packed as little-endian PCM16 bytes.
    pub fn snapshot_all_bytes(&self) -> Vec<u8> {
        samples_to_le_bytes(&self.snapshot_all())
    }

    /// Return up to the most recent `ms` milliseconds packed as little-endian PCM16 bytes.
    pub fn snapshot_last_ms_bytes(&self, ms: u32) -> Vec<u8> {
        samples_to_le_bytes(&self.snapshot_last_ms(ms))
    }

    fn extract_tail(state: &RingState, cap: usize, count: usize) -> Vec<i16> {
        if count == 0 {
            return Vec::new();
        }
        let start = (state.write_pos + cap - count) % cap;
        let mut out = Vec::with_capacity(count);
        let first = (cap - start).min(count);
        out.extend_from_slice(&state.buf[start..start + first]);
        let rem = count - first;
        if rem > 0 {
            out.extend_from_slice(&state.buf[..rem]);
        }
        out
    }
}

fn samples_to_le_bytes(samples: &[i16]) -> Vec<u8> {
    let mut out = Vec::with_capacity(samples.len() * 2);
    for &s in samples {
        out.extend_from_slice(&s.to_le_bytes());
    }
    out
}

/// Zero-copy normalized RMS amplitude in `[0.0, 1.0]` directly over little-endian PCM16 bytes.
/// Any trailing odd byte is ignored.
pub fn rms_level_i16_bytes(pcm_bytes: &[u8]) -> f32 {
    let chunks = pcm_bytes.chunks_exact(2);
    let count = chunks.len();
    if count == 0 {
        return 0.0;
    }
    let mut sum_sq = 0.0_f64;
    for chunk in chunks {
        let v = i16::from_le_bytes([chunk[0], chunk[1]]) as f64 / 32768.0;
        sum_sq += v * v;
    }
    (sum_sq / count as f64).sqrt() as f32
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::recorder::rms_level;
    use std::sync::Arc;
    use std::thread;

    #[test]
    fn default_capacity_and_basic_push_snapshot() {
        let rb = AudioRingBuffer::default();
        assert_eq!(rb.capacity(), 32_000);
        assert_eq!(rb.sample_rate(), 16_000);
        assert!(rb.is_empty());
        assert_eq!(rb.len(), 0);
        assert_eq!(rb.snapshot_all(), Vec::<i16>::new());
        assert_eq!(rb.snapshot_last_ms(500), Vec::<i16>::new());

        rb.push_samples(&[1, 2, 3, 4]);
        assert_eq!(rb.len(), 4);
        assert_eq!(rb.snapshot_all(), vec![1, 2, 3, 4]);

        rb.clear();
        assert_eq!(rb.len(), 0);
        assert!(rb.snapshot_all().is_empty());
    }

    #[test]
    fn wraparound_samples_and_bytes_and_ms() {
        let rb = AudioRingBuffer::new(16, 1_000); // 16 ms @ 1 kHz (1 sample/ms)
        rb.push_samples(&(0..10).collect::<Vec<i16>>());
        assert_eq!(rb.len(), 10);
        assert_eq!(rb.snapshot_last_ms(4), vec![6, 7, 8, 9]);

        // Wrap around via push_bytes (samples 10..22 -> last 16 are 6..22)
        let mut bytes = Vec::new();
        for s in 10i16..22 {
            bytes.extend_from_slice(&s.to_le_bytes());
        }
        bytes.push(0xAA); // trailing odd byte must be ignored
        rb.push_bytes(&bytes);
        assert_eq!(rb.len(), 16);
        assert_eq!(rb.snapshot_all(), (6..22).collect::<Vec<i16>>());
        assert_eq!(rb.snapshot_last_ms(5), vec![17, 18, 19, 20, 21]);
        assert_eq!(rb.snapshot_last_ms(100), (6..22).collect::<Vec<i16>>());
        assert_eq!(rb.snapshot_last_ms(0), Vec::<i16>::new());
    }

    #[test]
    fn oversized_push_keeps_tail() {
        let rb = AudioRingBuffer::new(4, 16_000);
        rb.push_samples(&[10, 20, 30, 40, 50, 60]);
        assert_eq!(rb.len(), 4);
        assert_eq!(rb.snapshot_all(), vec![30, 40, 50, 60]);

        let mut raw = Vec::new();
        for s in 1i16..=7 {
            raw.extend_from_slice(&s.to_le_bytes());
        }
        rb.push_bytes(&raw);
        assert_eq!(rb.len(), 4);
        assert_eq!(rb.snapshot_all(), vec![4, 5, 6, 7]);
    }

    #[test]
    fn rms_level_i16_bytes_matches_rms_level() {
        assert_eq!(rms_level_i16_bytes(&[]), 0.0);
        assert_eq!(rms_level_i16_bytes(&[0xFF]), 0.0);

        let samples: Vec<i16> = vec![1000, -1000, 16384, -16384, 0, 32767, -32768];
        let mut bytes = Vec::with_capacity(samples.len() * 2 + 1);
        for &s in &samples {
            bytes.extend_from_slice(&s.to_le_bytes());
        }
        let expected = rms_level(&samples) as f32;
        assert!((rms_level_i16_bytes(&bytes) - expected).abs() < 1e-6);

        // Trailing odd byte does not alter RMS
        bytes.push(0x7F);
        assert!((rms_level_i16_bytes(&bytes) - expected).abs() < 1e-6);
    }

    #[test]
    fn concurrent_push_and_snapshot_is_thread_safe() {
        let rb = Arc::new(AudioRingBuffer::new(1024, 16_000));
        let writer = Arc::clone(&rb);
        let reader = Arc::clone(&rb);

        let w = thread::spawn(move || {
            for i in 0..200i16 {
                let chunk = [i; 32];
                writer.push_samples(&chunk);
            }
        });
        let r = thread::spawn(move || {
            for _ in 0..200 {
                let snap = reader.snapshot_last_ms(20);
                assert!(snap.len() <= 320);
            }
        });

        w.join().unwrap();
        r.join().unwrap();
        assert_eq!(rb.len(), 1024);
    }
}
