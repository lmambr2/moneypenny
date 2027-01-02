// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Real 2-bus 48 kHz stereo PCM mixer.
//!
//! - **Bus A (Music):** `ffmpeg` decoded tracks / streams with volume curve & smooth
//!   cosine duck ramp (120 ms = 6 frames).
//! - **Bus B (Voice / TTS / Bumpers / Duplex):** 48 kHz stereo frames pushed from Python
//!   with instant barge-in `flush_voice()` and automatic Bus A ducking while active.
//! - **Master:** `soft_clip(Bus A * gain_a + Bus B * gain_b)` -> 3840-byte 20 ms frame.

use std::collections::VecDeque;

use crate::audio::pcm::{PLAYBACK_VOLUME_CURVE, StreamResampler, soft_clip_i16};
use crate::audio::{FRAME_SAMPLES_STEREO, PCM_FRAME_BYTES, Result};

/// 6 frames * 20 ms = 120 ms smooth duck ramp.
const DUCK_RAMP_FRAMES: f64 = 6.0;
/// Cap Bus A queue at ~2.2 seconds (110 frames) to support up to 2.0s smooth track crossfades
/// while keeping pause/stop/seek instantaneous via `music_paused` and `clear_music()`.
const MAX_BUS_A_FRAMES: usize = 110;
/// Cap Bus B queue at ~30 seconds (1500 frames) for long streamed TTS replies.
const MAX_BUS_B_FRAMES: usize = 1_500;

#[derive(Debug, Clone, Copy)]
pub struct MixerConfig {
    /// Music slider 0..=100 (default 50).
    pub music_volume: f64,
    /// Target music volume percentage while ducked (default 15).
    pub duck_volume: f64,
    /// Voice/TTS Bus B gain multiplier (default 0.85, range 0.0..=2.0).
    pub voice_gain: f64,
}

impl Default for MixerConfig {
    fn default() -> Self {
        Self {
            music_volume: 50.0,
            duck_volume: 15.0,
            voice_gain: 0.85,
        }
    }
}

#[derive(Debug, Clone, Copy, Default)]
pub struct MixerStats {
    pub bus_a_frames: usize,
    pub bus_b_frames: usize,
    pub duck_progress: f64,
    pub active_utterance_id: Option<u32>,
}

struct VoiceFrame {
    utterance_id: u32,
    samples: Vec<i16>,
}

pub struct AudioMixer {
    config: MixerConfig,
    bus_a: VecDeque<Vec<i16>>,
    bus_a_fade_out: VecDeque<Vec<i16>>,
    crossfade_total: usize,
    crossfade_pos: usize,
    music_paused: bool,
    bus_b: VecDeque<VoiceFrame>,
    /// Leftover Bus B samples not yet filling a full 1920-sample (20 ms stereo) frame.
    bus_b_tail: Vec<i16>,
    bus_b_tail_utterance: u32,
    /// Explicit STT/wake duck requested by voice pipeline (even before TTS starts).
    explicit_duck: bool,
    /// Smooth ramp progress 0.0 (unducked) ..= 1.0 (fully ducked).
    duck_progress: f64,
    /// Current utterance id being mixed on Bus B.
    active_utterance: Option<u32>,
    /// Fractional resample position for the active Bus B utterance.
    voice_resample: StreamResampler,
}

impl Default for AudioMixer {
    fn default() -> Self {
        Self::new(MixerConfig::default())
    }
}

impl AudioMixer {
    pub fn new(config: MixerConfig) -> Self {
        Self {
            config,
            bus_a: VecDeque::with_capacity(MAX_BUS_A_FRAMES),
            bus_a_fade_out: VecDeque::new(),
            crossfade_total: 0,
            crossfade_pos: 0,
            music_paused: false,
            bus_b: VecDeque::with_capacity(64),
            bus_b_tail: Vec::with_capacity(FRAME_SAMPLES_STEREO),
            bus_b_tail_utterance: 0,
            explicit_duck: false,
            duck_progress: 0.0,
            active_utterance: None,
            voice_resample: StreamResampler::default(),
        }
    }

    pub fn set_music_volume(&mut self, volume_pct: f64) {
        self.config.music_volume = volume_pct.clamp(0.0, 100.0);
    }

    pub fn set_duck_volume(&mut self, duck_pct: f64) {
        self.config.duck_volume = duck_pct.clamp(0.0, 100.0);
    }

    pub fn set_voice_gain(&mut self, gain: f64) {
        self.config.voice_gain = gain.clamp(0.0, 2.0);
    }

    pub fn set_explicit_duck(&mut self, active: bool) {
        self.explicit_duck = active;
    }

    pub fn set_music_paused(&mut self, paused: bool) {
        self.music_paused = paused;
    }

    pub fn music_volume(&self) -> f64 {
        self.config.music_volume
    }

    pub fn duck_volume(&self) -> f64 {
        self.config.duck_volume
    }

    pub fn bus_a_has_capacity(&self) -> bool {
        self.bus_a.len() < MAX_BUS_A_FRAMES
    }

    /// Push one 20 ms 48 kHz stereo frame (3840 bytes) onto Bus A (Music).
    pub fn push_music_frame(&mut self, pcm_3840: &[u8]) -> bool {
        if self.bus_a.len() >= MAX_BUS_A_FRAMES || pcm_3840.len() != PCM_FRAME_BYTES {
            return false;
        }
        let mut samples = Vec::with_capacity(FRAME_SAMPLES_STEREO);
        for c in pcm_3840.as_chunks::<2>().0 {
            samples.push(i16::from_le_bytes(*c));
        }
        self.bus_a.push_back(samples);
        true
    }

    pub fn clear_music(&mut self) {
        self.bus_a.clear();
        self.bus_a_fade_out.clear();
        self.crossfade_total = 0;
        self.crossfade_pos = 0;
        self.music_paused = false;
    }

    /// Move buffered Bus A tail into a cosine fade-out deck so incoming Bus A frames
    /// from the next track smoothly crossfade without gaps or clicks.
    pub fn begin_crossfade(&mut self, crossfade_frames: usize) {
        if crossfade_frames == 0 || self.bus_a.is_empty() {
            self.clear_music();
            return;
        }
        self.bus_a_fade_out.clear();
        let n = self.bus_a.len().min(crossfade_frames);
        for _ in 0..n {
            if let Some(f) = self.bus_a.pop_front() {
                self.bus_a_fade_out.push_back(f);
            }
        }
        self.bus_a.clear();
        self.crossfade_total = self.bus_a_fade_out.len();
        self.crossfade_pos = 0;
        self.music_paused = false;
    }

    /// Push arbitrary-rate mono/stereo s16le PCM onto Bus B (Voice / TTS / Bumpers / Duplex).
    pub fn push_voice_pcm(
        &mut self,
        utterance_id: u32,
        sample_rate: u32,
        channels: u32,
        pcm: &[u8],
    ) -> Result<usize> {
        if self.bus_b_tail_utterance != utterance_id {
            self.append_resample_tail();
            if !self.bus_b_tail.is_empty() {
                self.flush_tail_padded();
            }
            self.voice_resample.reset();
        }
        self.bus_b_tail_utterance = utterance_id;

        let resampled = self.voice_resample.push(pcm, sample_rate, channels)?;

        let mut queued = 0usize;
        for &s in &resampled {
            self.bus_b_tail.push(s);
            if self.bus_b_tail.len() == FRAME_SAMPLES_STEREO {
                if self.bus_b.len() >= MAX_BUS_B_FRAMES {
                    self.bus_b.pop_front();
                }
                let frame = std::mem::replace(
                    &mut self.bus_b_tail,
                    Vec::with_capacity(FRAME_SAMPLES_STEREO),
                );
                self.bus_b.push_back(VoiceFrame {
                    utterance_id,
                    samples: frame,
                });
                queued += 1;
            }
        }
        Ok(queued)
    }

    /// Pad any trailing partial samples of the current Bus B utterance into a final 20 ms frame.
    pub fn finish_voice_utterance(&mut self, utterance_id: u32) {
        if self.bus_b_tail_utterance == utterance_id {
            self.append_resample_tail();
            if !self.bus_b_tail.is_empty() {
                self.flush_tail_padded();
            }
        }
    }

    fn append_resample_tail(&mut self) {
        let extra = self.voice_resample.finish();
        self.bus_b_tail.extend(extra);
    }

    fn flush_tail_padded(&mut self) {
        if self.bus_b_tail.is_empty() {
            return;
        }
        self.bus_b_tail.resize(FRAME_SAMPLES_STEREO, 0);
        if self.bus_b.len() >= MAX_BUS_B_FRAMES {
            self.bus_b.pop_front();
        }
        let frame = std::mem::replace(
            &mut self.bus_b_tail,
            Vec::with_capacity(FRAME_SAMPLES_STEREO),
        );
        self.bus_b.push_back(VoiceFrame {
            utterance_id: self.bus_b_tail_utterance,
            samples: frame,
        });
    }

    /// Instant barge-in flush: immediately drops queued Bus B speech without stopping Bus A music.
    pub fn flush_voice(&mut self) {
        self.bus_b.clear();
        self.bus_b_tail.clear();
        self.active_utterance = None;
        self.voice_resample.reset();
    }

    pub fn stats(&self) -> MixerStats {
        MixerStats {
            bus_a_frames: self.bus_a.len(),
            bus_b_frames: self.bus_b.len(),
            duck_progress: self.duck_progress,
            active_utterance_id: self.active_utterance,
        }
    }

    /// Mix the next 20 ms master frame (3840 bytes).
    /// Returns `None` when both Bus A and Bus B are idle (so TS doesn't receive silent packets).
    pub fn next_frame(&mut self) -> Option<Vec<u8>> {
        let (a, fade_out) = if self.music_paused {
            (None, None)
        } else {
            (self.bus_a.pop_front(), self.bus_a_fade_out.pop_front())
        };
        let b = self.bus_b.pop_front();

        let voice_active = b.is_some();
        self.active_utterance = b.as_ref().map(|f| f.utterance_id);

        let should_duck = self.explicit_duck || voice_active;
        let step = 1.0 / DUCK_RAMP_FRAMES;
        if should_duck {
            self.duck_progress = (self.duck_progress + step).min(1.0);
        } else {
            self.duck_progress = (self.duck_progress - step).max(0.0);
        }

        if a.is_none() && fade_out.is_none() && b.is_none() {
            return None;
        }

        let (w_in, w_out) = if fade_out.is_some() {
            let t = if self.crossfade_total > 0 {
                (self.crossfade_pos as f64 / self.crossfade_total as f64).clamp(0.0, 1.0)
            } else {
                1.0
            };
            self.crossfade_pos = self.crossfade_pos.saturating_add(1);
            let wi = 0.5 * (1.0 - (std::f64::consts::PI * t).cos());
            (wi, 1.0 - wi)
        } else {
            (1.0, 0.0)
        };

        // Smooth cosine interpolation between normal volume and duck volume.
        let smooth_t = 0.5 * (1.0 - (std::f64::consts::PI * self.duck_progress).cos());
        let normal_vol = self.config.music_volume;
        let duck_vol = self.config.duck_volume.min(normal_vol);
        let effective_music_pct = normal_vol + (duck_vol - normal_vol) * smooth_t;
        let gain_a = (effective_music_pct / 100.0) * PLAYBACK_VOLUME_CURVE;
        let gain_b = self.config.voice_gain;

        let mut out = Vec::with_capacity(PCM_FRAME_BYTES);
        for i in 0..FRAME_SAMPLES_STEREO {
            let raw_a = a.as_ref().map_or(0.0, |buf| f64::from(buf[i]) * w_in)
                + fade_out
                    .as_ref()
                    .map_or(0.0, |old| f64::from(old[i]) * w_out);
            let va = raw_a * gain_a;
            let vb = b
                .as_ref()
                .map_or(0.0, |vf| f64::from(vf.samples[i]) * gain_b);
            let mixed = soft_clip_i16(va + vb);
            out.extend_from_slice(&mixed.to_le_bytes());
        }
        Some(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::pcm::{pcm_peak, samples_i16, samples_to_bytes};

    fn tone_frame(amplitude: i16) -> Vec<u8> {
        samples_to_bytes(&vec![amplitude; FRAME_SAMPLES_STEREO])
    }

    #[test]
    fn idle_mixer_returns_none() {
        let mut mixer = AudioMixer::default();
        assert!(mixer.next_frame().is_none());
    }

    #[test]
    fn bus_b_smoothly_ducks_bus_a_and_barge_in_flushes_only_bus_b() {
        let mut mixer = AudioMixer::new(MixerConfig {
            music_volume: 100.0,
            duck_volume: 10.0,
            voice_gain: 1.0,
        });
        assert_eq!(mixer.duck_volume(), 10.0);

        // Push 10 frames of music (Bus A)
        for _ in 0..10 {
            assert!(mixer.push_music_frame(&tone_frame(20_000)));
        }
        let unducked = mixer.next_frame().unwrap();
        let unducked_peak = pcm_peak(&unducked).unwrap();
        // 20_000 * 1.0 * 0.2 = 4000
        assert!((3950..=4050).contains(&unducked_peak));

        // Now push 8 frames of silent/quiet voice onto Bus B (auto-ducks Bus A)
        let voice_pcm = samples_to_bytes(&vec![0i16; FRAME_SAMPLES_STEREO * 8]);
        mixer.push_voice_pcm(1, 48_000, 2, &voice_pcm).unwrap();

        let mut ducked_peak = unducked_peak;
        for _ in 0..6 {
            let frame = mixer.next_frame().unwrap();
            ducked_peak = pcm_peak(&frame).unwrap();
        }
        // Fully ducked: 20_000 * 0.1 * 0.2 = 400
        assert!((380..=420).contains(&ducked_peak), "got {ducked_peak}");

        // Barge-in flush clears Bus B while Bus A continues uninterrupted!
        mixer.flush_voice();
        assert_eq!(mixer.stats().bus_b_frames, 0);
        assert!(mixer.stats().bus_a_frames > 0);
        let recovered = mixer.next_frame().unwrap();
        assert!(pcm_peak(&recovered).unwrap() > ducked_peak);
    }

    #[test]
    fn pause_gates_bus_a_immediately_while_allowing_bus_b_speech() {
        let mut mixer = AudioMixer::default();
        assert!(mixer.push_music_frame(&tone_frame(20_000)));
        mixer.set_music_paused(true);
        assert!(mixer.next_frame().is_none());
        assert_eq!(mixer.stats().bus_a_frames, 1);

        let mono = samples_to_bytes(&vec![10_000i16; 882]);
        mixer.push_voice_pcm(7, 22_050, 1, &mono).unwrap();
        mixer.finish_voice_utterance(7);
        assert!(mixer.next_frame().is_some());
        assert_eq!(mixer.stats().bus_a_frames, 1);

        mixer.set_music_paused(false);
        mixer.flush_voice();
        assert!(mixer.next_frame().is_some());
        assert_eq!(mixer.stats().bus_a_frames, 0);
    }

    #[test]
    fn crossfade_blends_outgoing_and_incoming_bus_a_smoothly() {
        let mut mixer = AudioMixer::new(MixerConfig {
            music_volume: 100.0,
            duck_volume: 15.0,
            voice_gain: 1.0,
        });
        for _ in 0..5 {
            mixer.push_music_frame(&tone_frame(20_000));
        }
        mixer.begin_crossfade(4);
        assert_eq!(mixer.stats().bus_a_frames, 0);
        for _ in 0..5 {
            mixer.push_music_frame(&tone_frame(10_000));
        }
        let first = mixer.next_frame().unwrap();
        // t = 0 -> 100% outgoing (20_000 * 0.2 = 4000)
        assert!((3950..=4050).contains(&pcm_peak(&first).unwrap()));
        let _ = mixer.next_frame().unwrap();
        let _ = mixer.next_frame().unwrap();
        let _ = mixer.next_frame().unwrap();
        let after = mixer.next_frame().unwrap();
        // After crossfade -> 100% incoming (10_000 * 0.2 = 2000)
        assert!((1950..=2050).contains(&pcm_peak(&after).unwrap()));
    }

    #[test]
    fn voice_on_bus_b_plays_even_when_music_is_idle() {
        let mut mixer = AudioMixer::default();
        // Piper-like 22050 Hz mono voice chunk (~40 ms = 882 samples)
        let mono = samples_to_bytes(&vec![10_000i16; 882]);
        let queued = mixer.push_voice_pcm(42, 22_050, 1, &mono).unwrap();
        mixer.finish_voice_utterance(42);
        assert!(queued >= 1);
        let out = mixer.next_frame().unwrap();
        assert_eq!(out.len(), PCM_FRAME_BYTES);
        assert!(pcm_peak(&out).unwrap() > 5_000);
    }

    #[test]
    fn chunked_24k_voice_does_not_repeat_the_chunk_edge() {
        let mut mixer = AudioMixer::new(MixerConfig {
            music_volume: 0.0,
            duck_volume: 0.0,
            voice_gain: 1.0,
        });
        let mono: Vec<i16> = (0..960).map(|i| (i * 30) as i16).collect();
        let first = samples_to_bytes(&mono[..480]);
        let second = samples_to_bytes(&mono[480..]);
        mixer.push_voice_pcm(1, 24_000, 1, &first).unwrap();
        mixer.push_voice_pcm(1, 24_000, 1, &second).unwrap();
        let frame = mixer.next_frame().unwrap();
        let samples = samples_i16(&frame).unwrap();
        // Output frame 959 is the 24 kHz chunk boundary (source pos 479.5).
        assert_eq!(samples[959 * 2], 14_385);
        assert_eq!(samples[959 * 2 + 1], 14_385);
    }

    #[test]
    fn flush_voice_drops_the_resampler_phase() {
        let mut mixer = AudioMixer::new(MixerConfig {
            music_volume: 0.0,
            duck_volume: 0.0,
            voice_gain: 1.0,
        });
        let mono: Vec<i16> = (0..960).map(|i| (i * 30) as i16).collect();
        mixer
            .push_voice_pcm(1, 24_000, 1, &samples_to_bytes(&mono[..480]))
            .unwrap();
        mixer.flush_voice();
        mixer
            .push_voice_pcm(1, 24_000, 1, &samples_to_bytes(&mono[480..]))
            .unwrap();
        mixer.finish_voice_utterance(1);
        let frame = mixer.next_frame().unwrap();
        let samples = samples_i16(&frame).unwrap();
        assert_eq!(samples[0], 14_400);
        assert_eq!(samples[1], 14_400);
    }
}
