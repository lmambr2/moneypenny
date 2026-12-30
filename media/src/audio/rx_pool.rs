// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Per-speaker Opus decoder pool (`HashMap<i32, SpeakerDecoder>`).
//!
//! Fixes the v1 bug where a single shared decoder corrupted Opus state whenever
//! two TeamSpeak users spoke concurrently. Each `speaker_clid` maintains its own
//! `NativeOpus` instance and is automatically evicted after `IDLE_TTL`.

use std::collections::HashMap;
use std::time::{Duration, Instant};

use crate::audio::codec::NativeOpus;
use crate::audio::pcm::{downsample_48k_to_16k_mono, downsample_48k_to_24k_mono};
use crate::audio::{AudioError, Result, SAMPLE_RATE};

const IDLE_TTL: Duration = Duration::from_secs(30);

struct SpeakerState {
    decoder: NativeOpus,
    channels: u32,
    last_seen: Instant,
}

#[derive(Debug)]
pub struct DecodedVoice {
    pub speaker_id: i32,
    /// 16 kHz mono s16le PCM ready for VAD/STT/Duplex ingestion.
    pub pcm_16k: Vec<u8>,
    pub dtx: bool,
}

pub struct SpeakerDecoderPool {
    speakers: HashMap<i32, SpeakerState>,
}

impl Default for SpeakerDecoderPool {
    fn default() -> Self {
        Self::new()
    }
}

impl SpeakerDecoderPool {
    pub fn new() -> Self {
        Self {
            speakers: HashMap::new(),
        }
    }

    pub fn active_speakers(&self) -> usize {
        self.speakers.len()
    }

    /// Decode an incoming TeamSpeak Opus packet for `speaker_id`.
    /// `codec == 5` is Opus Music (stereo); `codec == 4` is Opus Voice (mono).
    pub fn decode_packet(
        &mut self,
        speaker_id: i32,
        codec: u8,
        opus: &[u8],
        sample_rate: u32,
    ) -> Result<Option<DecodedVoice>> {
        let now = Instant::now();
        self.evict_stale(now);

        let channels = if codec == 5 { 2 } else { 1 };
        let needs_recreate = self
            .speakers
            .get(&speaker_id)
            .is_none_or(|s| s.channels != channels);

        if needs_recreate {
            let decoder = NativeOpus::new(SAMPLE_RATE, channels)?;
            self.speakers.insert(
                speaker_id,
                SpeakerState {
                    decoder,
                    channels,
                    last_seen: now,
                },
            );
        }

        let state = self
            .speakers
            .get_mut(&speaker_id)
            .ok_or_else(|| AudioError::Opus("speaker state missing".into()))?;
        state.last_seen = now;

        let res = state.decoder.decode_voice(opus)?;
        if !res.ok {
            if res.reason == "dtx" {
                return Ok(Some(DecodedVoice {
                    speaker_id,
                    pcm_16k: Vec::new(),
                    dtx: true,
                }));
            }
            return Ok(None);
        }

        let pcm_16k = if sample_rate == 24_000 {
            downsample_48k_to_24k_mono(&res.pcm, state.channels)?
        } else {
            downsample_48k_to_16k_mono(&res.pcm, state.channels)?
        };
        Ok(Some(DecodedVoice {
            speaker_id,
            pcm_16k,
            dtx: false,
        }))
    }

    pub fn remove_speaker(&mut self, speaker_id: i32) {
        self.speakers.remove(&speaker_id);
    }

    pub fn evict_stale(&mut self, now: Instant) {
        self.speakers
            .retain(|_, s| now.duration_since(s.last_seen) < IDLE_TTL);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::pcm::{samples_i16, samples_to_bytes};

    #[test]
    fn concurrent_speakers_have_isolated_decoders() {
        let mut enc_a = NativeOpus::new(48_000, 1).unwrap();
        let mut enc_b = NativeOpus::new(48_000, 1).unwrap();
        let mut pool = SpeakerDecoderPool::new();

        // Speaker A: 440 Hz tone; Speaker B: 880 Hz tone interleaved every 20 ms
        for frame_idx in 0..10 {
            let mut pcm_a = Vec::with_capacity(960);
            let mut pcm_b = Vec::with_capacity(960);
            for i in 0..960 {
                let t = ((frame_idx * 960 + i) as f64) / 48_000.0;
                pcm_a.push((12_000.0 * (2.0 * std::f64::consts::PI * 440.0 * t).sin()) as i16);
                pcm_b.push((12_000.0 * (2.0 * std::f64::consts::PI * 880.0 * t).sin()) as i16);
            }
            let pkt_a = enc_a.encode(&samples_to_bytes(&pcm_a)).unwrap();
            let pkt_b = enc_b.encode(&samples_to_bytes(&pcm_b)).unwrap();

            let out_a = pool.decode_packet(101, 4, &pkt_a, 16_000).unwrap().unwrap();
            let out_b = pool.decode_packet(202, 4, &pkt_b, 16_000).unwrap().unwrap();
            assert_eq!(out_a.speaker_id, 101);
            assert_eq!(out_b.speaker_id, 202);
            assert_eq!(out_a.pcm_16k.len(), 320 * 2);
            assert_eq!(out_b.pcm_16k.len(), 320 * 2);
            assert!(!samples_i16(&out_a.pcm_16k).unwrap().is_empty());
        }
        assert_eq!(pool.active_speakers(), 2);
    }
}
