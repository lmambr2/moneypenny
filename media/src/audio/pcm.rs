// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! s16le PCM utilities: peak, RMS, scaling, soft-clip limiting, 48k->16k RX downsampling,
//! and arbitrary-rate mono/stereo -> 48 kHz stereo resampling for Bus B TTS/duplex audio.

use crate::audio::{AudioError, Result};

pub const MIN_PCM_BOOST_PEAK: u32 = 80;
pub const STT_TARGET_PEAK: u32 = 12_000;
pub const STT_CLIP_PEAK: u32 = 24_000;
pub const PLAYBACK_VOLUME_CURVE: f64 = 0.2;

pub fn samples_i16(bytes: &[u8]) -> Result<Vec<i16>> {
    if !bytes.len().is_multiple_of(2) {
        return Err(AudioError::OddPcmLength);
    }
    Ok(bytes
        .as_chunks::<2>()
        .0
        .iter()
        .map(|c| i16::from_le_bytes(*c))
        .collect())
}

pub fn samples_to_bytes(samples: &[i16]) -> Vec<u8> {
    let mut out = Vec::with_capacity(samples.len() * 2);
    for &s in samples {
        out.extend_from_slice(&s.to_le_bytes());
    }
    out
}

pub fn pcm_peak(pcm: &[u8]) -> Result<u32> {
    let samples = samples_i16(pcm)?;
    Ok(samples
        .iter()
        .map(|&s| (s as i32).unsigned_abs())
        .max()
        .unwrap_or(0))
}

pub fn pcm_rms(pcm: &[u8]) -> Result<f64> {
    let samples = samples_i16(pcm)?;
    if samples.is_empty() {
        return Ok(0.0);
    }
    let sum_sq: f64 = samples.iter().map(|&s| f64::from(s) * f64::from(s)).sum();
    Ok((sum_sq / samples.len() as f64).sqrt())
}

/// Soft-clip limiter: linear below threshold (28,000), gentle asymptotic curve up to 32,767.
#[inline]
pub fn soft_clip_i16(sample: f64) -> i16 {
    const KNEE: f64 = 28_000.0;
    const CEIL: f64 = 32_767.0;
    const HEADROOM: f64 = CEIL - KNEE;
    let abs = sample.abs();
    let limited = if abs <= KNEE {
        sample
    } else {
        let excess = (abs - KNEE) / HEADROOM;
        let curved = KNEE + HEADROOM * excess.tanh();
        curved.copysign(sample)
    };
    limited.round().clamp(-32_768.0, 32_767.0) as i16
}

/// Downsample 48 kHz mono or stereo s16le PCM by 3x to 16 kHz mono s16le PCM for VAD/STT.
/// Uses 3-sample box averaging (anti-aliasing low-pass before decimation).
pub fn downsample_48k_to_16k_mono(pcm: &[u8], channels: u32) -> Result<Vec<u8>> {
    if channels != 1 && channels != 2 {
        return Err(AudioError::Channels(channels));
    }
    let samples = samples_i16(pcm)?;
    let ch = channels as usize;
    let total_frames = samples.len() / ch;
    let out_frames = total_frames / 3;
    let mut out = Vec::with_capacity(out_frames * 2);

    for i in 0..out_frames {
        let mut acc: i32 = 0;
        for tap in 0..3 {
            let f = i * 3 + tap;
            if ch == 1 {
                acc += i32::from(samples[f]);
            } else {
                let l = i32::from(samples[f * 2]);
                let r = i32::from(samples[f * 2 + 1]);
                acc += (l + r) / 2;
            }
        }
        let s = (acc / 3).clamp(-32_768, 32_767) as i16;
        out.extend_from_slice(&s.to_le_bytes());
    }
    Ok(out)
}

/// Downsample 48 kHz mono or stereo s16le PCM by 2x to 24 kHz mono s16le PCM.
/// Uses a symmetric 4-tap FIR ([-1, 9, 9, -1] / 16, DC gain 1). Stereo is downmixed first.
pub fn downsample_48k_to_24k_mono(pcm: &[u8], channels: u32) -> Result<Vec<u8>> {
    if channels != 1 && channels != 2 {
        return Err(AudioError::Channels(channels));
    }
    let samples = samples_i16(pcm)?;
    let ch = channels as usize;
    let total_frames = samples.len() / ch;
    let out_frames = total_frames / 2;
    if out_frames == 0 {
        return Ok(Vec::new());
    }
    let mono: Vec<i32> = (0..total_frames)
        .map(|f| {
            if ch == 1 {
                i32::from(samples[f])
            } else {
                (i32::from(samples[f * 2]) + i32::from(samples[f * 2 + 1])) / 2
            }
        })
        .collect();
    let mut out = Vec::with_capacity(out_frames * 2);
    let taps: [i32; 4] = [-1, 9, 9, -1];
    for i in 0..out_frames {
        let mut acc: i32 = 0;
        for (tap_idx, &tap) in taps.iter().enumerate() {
            let f = (i * 2) + tap_idx;
            let f = f.clamp(0, total_frames - 1);
            acc += tap * mono[f];
        }
        let s = (acc / 16).clamp(-32_768, 32_767) as i16;
        out.extend_from_slice(&s.to_le_bytes());
    }
    Ok(out)
}

/// Resample arbitrary sample-rate mono or stereo s16le PCM into 48 kHz interleaved stereo s16le.
/// Used to feed Piper TTS (22050/24000 Hz mono) or duplex S2S (16000/24000/48000 Hz) into Bus B.
pub fn resample_to_48k_stereo(pcm: &[u8], src_rate: u32, src_channels: u32) -> Result<Vec<i16>> {
    if src_channels != 1 && src_channels != 2 {
        return Err(AudioError::Channels(src_channels));
    }
    if !(8_000..=96_000).contains(&src_rate) {
        return Err(AudioError::SampleRate(src_rate));
    }
    let samples = samples_i16(pcm)?;
    let ch = src_channels as usize;
    let src_frames = samples.len() / ch;
    if src_frames == 0 {
        return Ok(Vec::new());
    }

    if src_rate == 24_000 && src_channels == 1 {
        // Exact 2x upsample: even output frame = source sample copied to L/R;
        // odd output frame = average of neighboring source samples, copied to L/R.
        let mut out = Vec::with_capacity(src_frames * 2 * 2);
        for i in 0..(src_frames * 2) {
            let (a, b) = if i % 2 == 0 {
                let j = i / 2;
                (samples[j], samples[j])
            } else {
                let j = i / 2;
                let j1 = (j + 1).min(src_frames - 1);
                (samples[j], samples[j1])
            };
            let v = ((i32::from(a) + i32::from(b)) / 2).clamp(-32_768, 32_767) as i16;
            out.push(v);
            out.push(v);
        }
        return Ok(out);
    }

    if src_rate == 48_000 && src_channels == 2 {
        return Ok(samples);
    }
    if src_rate == 48_000 && src_channels == 1 {
        let mut out = Vec::with_capacity(src_frames * 2);
        for &s in &samples {
            out.push(s);
            out.push(s);
        }
        return Ok(out);
    }

    let ratio = f64::from(src_rate) / 48_000.0;
    let dst_frames = ((src_frames as f64) / ratio).round() as usize;
    let mut out = Vec::with_capacity(dst_frames * 2);

    for i in 0..dst_frames {
        let pos = (i as f64) * ratio;
        let idx0 = (pos.floor() as usize).min(src_frames - 1);
        let idx1 = (idx0 + 1).min(src_frames - 1);
        let frac = pos - (idx0 as f64);

        if ch == 1 {
            let s0 = f64::from(samples[idx0]);
            let s1 = f64::from(samples[idx1]);
            let v = (s0 + (s1 - s0) * frac).round().clamp(-32_768.0, 32_767.0) as i16;
            out.push(v);
            out.push(v);
        } else {
            let l0 = f64::from(samples[idx0 * 2]);
            let r0 = f64::from(samples[idx0 * 2 + 1]);
            let l1 = f64::from(samples[idx1 * 2]);
            let r1 = f64::from(samples[idx1 * 2 + 1]);
            let l = (l0 + (l1 - l0) * frac).round().clamp(-32_768.0, 32_767.0) as i16;
            let r = (r0 + (r1 - r0) * frac).round().clamp(-32_768.0, 32_767.0) as i16;
            out.push(l);
            out.push(r);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn downsample_48k_stereo_to_16k_mono_preserves_length_and_dc() {
        // 960 stereo frames (20 ms @ 48 kHz) -> 320 mono frames (20 ms @ 16 kHz)
        let stereo = vec![1000i16; 960 * 2];
        let raw = samples_to_bytes(&stereo);
        let down = downsample_48k_to_16k_mono(&raw, 2).unwrap();
        assert_eq!(down.len(), 320 * 2);
        let out_samples = samples_i16(&down).unwrap();
        assert!(out_samples.iter().all(|&s| s == 1000));
    }

    #[test]
    fn resample_piper_22050_mono_to_48k_stereo() {
        // 100 ms @ 22050 Hz mono = 2205 samples -> ~4800 stereo frames = 9600 i16 samples
        let mono = vec![5000i16; 2205];
        let raw = samples_to_bytes(&mono);
        let up = resample_to_48k_stereo(&raw, 22_050, 1).unwrap();
        assert_eq!(up.len(), 4800 * 2);
        assert_eq!(up[0], 5000);
        assert_eq!(up[1], 5000);
    }

    #[test]
    fn downsample_48k_stereo_to_24k_mono_preserves_length_and_dc() {
        // 960 stereo frames (20 ms @ 48 kHz) -> 480 mono frames (20 ms @ 24 kHz)
        let stereo = vec![1000i16; 960 * 2];
        let raw = samples_to_bytes(&stereo);
        let down = downsample_48k_to_24k_mono(&raw, 2).unwrap();
        assert_eq!(down.len(), 480 * 2);
        let out_samples = samples_i16(&down).unwrap();
        assert!(out_samples.iter().all(|&s| s == 1000));
    }

    #[test]
    fn downsample_48k_to_24k_mono_full_scale_dc_no_overflow() {
        for &dc in &[i16::MAX, i16::MIN] {
            let stereo = vec![dc; 100];
            let raw = samples_to_bytes(&stereo);
            let down = downsample_48k_to_24k_mono(&raw, 2).unwrap();
            let out_samples = samples_i16(&down).unwrap();
            assert!(out_samples.iter().all(|&s| s == dc));
        }
    }

    #[test]
    fn resample_24k_mono_fast_path_expands_2x() {
        let mono = vec![5000i16; 1920];
        let raw = samples_to_bytes(&mono);
        let up = resample_to_48k_stereo(&raw, 24_000, 1).unwrap();
        assert_eq!(up.len(), 7680);
        assert_eq!(up[0], 5000);
        assert_eq!(up[1], 5000);
    }

    #[test]
    fn soft_clip_is_linear_below_knee_and_bounded_above() {
        assert_eq!(soft_clip_i16(10_000.0), 10_000);
        assert_eq!(soft_clip_i16(-20_000.0), -20_000);
        let loud = soft_clip_i16(60_000.0);
        assert!(loud > 28_000);
        let neg_loud = soft_clip_i16(-60_000.0);
        assert!(neg_loud < -28_000);
    }

    #[test]
    fn downsample_10khz_passes_and_22khz_is_quieter() {
        fn tone(freq_hz: f64) -> Vec<u8> {
            let n = 4800usize;
            let mut bytes = Vec::with_capacity(n * 2);
            for i in 0..n {
                let sample = (2.0 * std::f64::consts::PI * freq_hz * i as f64 / 48_000.0).sin();
                bytes.extend_from_slice(&((sample * 16_000.0).round() as i16).to_le_bytes());
            }
            bytes
        }
        fn rms(pcm: &[u8]) -> f64 {
            let samples = samples_i16(pcm).unwrap();
            let sum: f64 = samples
                .iter()
                .map(|sample| f64::from(*sample).powi(2))
                .sum();
            (sum / samples.len() as f64).sqrt()
        }
        let low = rms(&downsample_48k_to_24k_mono(&tone(1_000.0), 1).unwrap());
        let mid = rms(&downsample_48k_to_24k_mono(&tone(10_000.0), 1).unwrap());
        let high = rms(&downsample_48k_to_24k_mono(&tone(22_000.0), 1).unwrap());
        assert!(mid > low * 0.85, "10 kHz rms {mid} vs 1 kHz {low}");
        assert!(high < mid * 0.30, "22 kHz rms {high} vs 10 kHz {mid}");
    }
}
