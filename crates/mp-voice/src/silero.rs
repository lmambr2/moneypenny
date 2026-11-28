// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Silero VAD backend: optional HTTP Silero sidecar (`POST /vad`) with an
//! in-process pure-Rust speech-band + ZCR + adaptive noise-floor gate
//! (`SpectralSpeechGate`) as zero-ONNX local fallback.

use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Deserialize;

use crate::vad::to_mono_16k;

/// Effective VAD engine reported in `VoiceStatus`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VadMode {
    Energy,
    SileroAdaptive,
    SileroHttp,
}

impl VadMode {
    pub fn as_str(&self) -> &'static str {
        match self {
            VadMode::Energy => "energy",
            VadMode::SileroAdaptive => "silero-adaptive",
            VadMode::SileroHttp => "silero-http",
        }
    }

    pub fn from_config(vad_backend: &str, vad_url: &str) -> Self {
        if vad_backend.trim().eq_ignore_ascii_case("silero") {
            if !vad_url.trim().is_empty() {
                VadMode::SileroHttp
            } else {
                VadMode::SileroAdaptive
            }
        } else {
            VadMode::Energy
        }
    }
}

/// Pure-Rust speech-activity detector operating on 16 kHz mono frames.
///
/// Emphasizes the 150 Hz–3.4 kHz vocal band, rejects DC/mains hum and
/// high-frequency hiss via zero-crossing rate (ZCR), adapts to steady
/// background noise, and applies Silero-style probability hysteresis.
#[derive(Debug, Clone)]
pub struct SpectralSpeechGate {
    min_rms: f32,
    onset: f32,
    offset: f32,
    noise_floor: f32,
    hp_prev_in: f32,
    hp_prev_out: f32,
    lp_prev_out: f32,
    prob: f32,
    active: bool,
    warmup_frames: u32,
}

impl SpectralSpeechGate {
    /// Build a gate calibrated to the same s16 energy scale as `SilenceSegmenter`
    /// (`energy_threshold` in `[0..32768]`, typically `200..800`).
    pub fn new(energy_threshold: f64) -> Self {
        let min_rms = ((energy_threshold.clamp(40.0, 8_000.0)) / 32_768.0) as f32;
        Self {
            min_rms,
            onset: 0.50,
            offset: 0.35,
            noise_floor: min_rms * 0.5,
            hp_prev_in: 0.0,
            hp_prev_out: 0.0,
            lp_prev_out: 0.0,
            prob: 0.0,
            active: false,
            warmup_frames: 0,
        }
    }

    pub fn is_active(&self) -> bool {
        self.active
    }

    pub fn last_prob(&self) -> f32 {
        self.prob
    }

    pub fn reset(&mut self) {
        self.hp_prev_in = 0.0;
        self.hp_prev_out = 0.0;
        self.lp_prev_out = 0.0;
        self.prob = 0.0;
        self.active = false;
    }

    /// Score a s16le PCM frame and return speech probability in `[0.0, 1.0]`.
    pub fn score_pcm(&mut self, pcm: &[u8], sample_rate: u32, channels: u32) -> f32 {
        let samples = to_mono_16k(pcm, sample_rate, channels);
        self.score_16k(&samples)
    }

    /// Score 16 kHz mono float32 samples in `[-1.0, 1.0]`.
    pub fn score_16k(&mut self, samples: &[f32]) -> f32 {
        if samples.is_empty() {
            self.prob *= 0.7;
            if self.prob < self.offset {
                self.active = false;
            }
            return self.prob;
        }

        // 1-pole high-pass (~150 Hz @ 16 kHz) + 1-pole low-pass (~3.4 kHz @ 16 kHz).
        const ALPHA_HP: f32 = 0.94;
        const ALPHA_LP: f32 = 0.57;

        let mut full_sq = 0.0f64;
        let mut band_sq = 0.0f64;
        let mut crossings = 0u32;
        let mut prev_sign = self.hp_prev_out >= 0.0;

        for &x in samples {
            full_sq += (x as f64) * (x as f64);
            let hp = ALPHA_HP * (self.hp_prev_out + x - self.hp_prev_in);
            self.hp_prev_in = x;
            self.hp_prev_out = hp;
            let sign = hp >= 0.0;
            if sign != prev_sign {
                crossings += 1;
            }
            prev_sign = sign;
            let lp = self.lp_prev_out + ALPHA_LP * (hp - self.lp_prev_out);
            self.lp_prev_out = lp;
            band_sq += (lp as f64) * (lp as f64);
        }

        let n = samples.len() as f64;
        let full_rms = (full_sq / n).sqrt() as f32;
        let band_rms = (band_sq / n).sqrt() as f32;
        let zcr = crossings as f32 / samples.len() as f32;

        // Band concentration: vocal speech keeps most of its energy inside 150–3400 Hz.
        let band_ratio = if full_rms > 1e-6 {
            (band_rms / full_rms).clamp(0.0, 1.2)
        } else {
            0.0
        };

        // ZCR factor: voiced speech ~0.015–0.32; DC/hum <0.008; white hiss >0.42.
        let zcr_score = if !(0.008..=0.45).contains(&zcr) {
            0.0
        } else if (0.015..=0.34).contains(&zcr) {
            1.0
        } else if zcr < 0.015 {
            (zcr - 0.008) / (0.015 - 0.008)
        } else {
            (0.45 - zcr) / (0.45 - 0.34)
        };

        let floor = self.noise_floor.max(self.min_rms * 0.45);
        let snr = band_rms / (floor + 1e-6);

        // Energy gate: must clear absolute min_rms (relaxed slightly while active) AND SNR.
        let energy_gate = if self.active {
            self.min_rms * 0.65
        } else {
            self.min_rms
        };
        let level_score = if band_rms <= energy_gate * 0.4 {
            0.0
        } else {
            ((band_rms - energy_gate * 0.4) / (energy_gate * 0.9)).clamp(0.0, 1.0)
        };
        let snr_score = ((snr - 1.15) / 1.85).clamp(0.0, 1.0);
        let band_score = ((band_ratio - 0.25) / 0.45).clamp(0.0, 1.0);

        let frame_prob = (level_score * (0.45 * snr_score + 0.30 * band_score + 0.25 * zcr_score)
            * if zcr_score > 0.05 { 1.0 } else { 0.1 })
        .clamp(0.0, 1.0);

        // Smooth probability (fast attack, gentler release).
        let smooth = if frame_prob >= self.prob { 0.72 } else { 0.45 };
        self.prob = self.prob * (1.0 - smooth) + frame_prob * smooth;

        if self.active {
            if self.prob < self.offset {
                self.active = false;
            }
        } else if self.prob >= self.onset {
            self.active = true;
        }

        // Adapt noise floor slowly only on non-speech frames.
        if !self.active && band_rms < self.min_rms * 2.0 {
            let alpha = if self.warmup_frames < 10 { 0.15 } else { 0.02 };
            self.noise_floor =
                (self.noise_floor * (1.0 - alpha) + band_rms * alpha).clamp(self.min_rms * 0.2, self.min_rms * 1.2);
            self.warmup_frames = self.warmup_frames.saturating_add(1);
        }

        self.prob
    }

    pub fn is_speech(&mut self, pcm: &[u8], sample_rate: u32, channels: u32) -> bool {
        let _ = self.score_pcm(pcm, sample_rate, channels);
        self.active
    }
}

/// Optional HTTP Silero VAD sidecar client (`POST /vad`).
/// Fails open with a 15s backoff so voice capture never stalls if the sidecar is offline.
pub struct HttpSileroVadClient {
    url: String,
    http: reqwest::Client,
    backoff_until: Mutex<Option<Instant>>,
}

impl HttpSileroVadClient {
    pub fn new(url: impl Into<String>) -> Self {
        let url = url.into().trim().trim_end_matches('/').to_string();
        let http = reqwest::Client::builder()
            .timeout(Duration::from_millis(250))
            .build()
            .expect("reqwest");
        Self {
            url,
            http,
            backoff_until: Mutex::new(None),
        }
    }

    pub fn is_configured(&self) -> bool {
        !self.url.is_empty()
    }

    fn vad_endpoint(&self) -> String {
        if self.url.ends_with("/vad") {
            self.url.clone()
        } else {
            format!("{}/vad", self.url)
        }
    }

    fn health_endpoint(&self) -> String {
        let base = self.url.strip_suffix("/vad").unwrap_or(&self.url);
        format!("{base}/health")
    }

    pub async fn probe(&self) -> bool {
        if !self.is_configured() {
            return false;
        }
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(2))
            .build();
        let Ok(client) = client else {
            return false;
        };
        client
            .get(self.health_endpoint())
            .send()
            .await
            .map(|r| r.status().is_success())
            .unwrap_or(false)
    }

    /// Score PCM via HTTP sidecar. Returns `None` when unconfigured, backed off,
    /// or unreachable so callers fall back to `SpectralSpeechGate`.
    pub async fn score_pcm(
        &self,
        client_id: i32,
        pcm: &[u8],
        sample_rate: u32,
        channels: u32,
    ) -> Option<f32> {
        if !self.is_configured() || pcm.len() < 2 {
            return None;
        }
        {
            let guard = self.backoff_until.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(until) = *guard
                && Instant::now() < until
            {
                return None;
            }
        }
        let mono_16k = to_mono_16k(pcm, sample_rate, channels);
        let mut s16_bytes = Vec::with_capacity(mono_16k.len() * 2);
        for s in mono_16k {
            let v = (s.clamp(-1.0, 1.0) * 32_767.0).round() as i16;
            s16_bytes.extend_from_slice(&v.to_le_bytes());
        }
        let res = self
            .http
            .post(self.vad_endpoint())
            .header("content-type", "application/octet-stream")
            .header("X-Sample-Rate", "16000")
            .header("X-Channels", "1")
            .header("X-Client-Id", client_id.to_string())
            .body(s16_bytes)
            .send()
            .await;

        match res {
            Ok(resp) if resp.status().is_success() => match resp.json::<VadResponse>().await {
                Ok(body) => {
                    *self.backoff_until.lock().unwrap_or_else(|e| e.into_inner()) = None;
                    body.probability()
                }
                Err(_) => {
                    self.trip_backoff();
                    None
                }
            },
            _ => {
                self.trip_backoff();
                None
            }
        }
    }

    fn trip_backoff(&self) {
        *self.backoff_until.lock().unwrap_or_else(|e| e.into_inner()) =
            Some(Instant::now() + Duration::from_secs(15));
    }
}

#[derive(Deserialize)]
struct VadResponse {
    speech_prob: Option<f32>,
    #[serde(rename = "speechProb")]
    speech_prob_camel: Option<f32>,
    probability: Option<f32>,
    prob: Option<f32>,
    score: Option<f32>,
    speech: Option<bool>,
}

impl VadResponse {
    fn probability(&self) -> Option<f32> {
        if let Some(p) = self
            .speech_prob
            .or(self.speech_prob_camel)
            .or(self.probability)
            .or(self.prob)
            .or(self.score)
        {
            return Some(p.clamp(0.0, 1.0));
        }
        self.speech.map(|s| if s { 1.0 } else { 0.0 })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sine_pcm(freq_hz: f32, amp: f32, sr: u32, ms: u32) -> Vec<u8> {
        let n = (sr * ms / 1000) as usize;
        let mut out = Vec::with_capacity(n * 2);
        for i in 0..n {
            let t = i as f32 / sr as f32;
            let sample = (2.0 * std::f32::consts::PI * freq_hz * t).sin() * amp;
            let v = (sample.clamp(-1.0, 1.0) * 32_767.0).round() as i16;
            out.extend_from_slice(&v.to_le_bytes());
        }
        out
    }

    fn dc_pcm(amp: i16, sr: u32, ms: u32) -> Vec<u8> {
        let n = (sr * ms / 1000) as usize;
        let mut out = Vec::with_capacity(n * 2);
        for _ in 0..n {
            out.extend_from_slice(&amp.to_le_bytes());
        }
        out
    }

    fn alternating_hiss_pcm(amp: i16, sr: u32, ms: u32) -> Vec<u8> {
        let n = (sr * ms / 1000) as usize;
        let mut out = Vec::with_capacity(n * 2);
        for i in 0..n {
            let v = if i % 2 == 0 { amp } else { -amp };
            out.extend_from_slice(&v.to_le_bytes());
        }
        out
    }

    #[test]
    fn spectral_gate_rejects_silence_dc_and_nyquist_hiss() {
        let mut gate = SpectralSpeechGate::new(400.0);
        let silence = dc_pcm(0, 16_000, 20);
        assert!(!gate.is_speech(&silence, 16_000, 1));

        // Large DC offset has high RMS, but zero vocal-band energy / ZCR.
        let dc = dc_pcm(6000, 16_000, 20);
        for _ in 0..5 {
            assert!(!gate.is_speech(&dc, 16_000, 1));
        }

        // Nyquist alternating hiss (ZCR ~ 1.0) is rejected as non-speech.
        let hiss = alternating_hiss_pcm(4000, 16_000, 20);
        for _ in 0..5 {
            assert!(!gate.is_speech(&hiss, 16_000, 1));
        }
    }

    #[test]
    fn spectral_gate_detects_vocal_band_speech_and_releases_on_silence() {
        let mut gate = SpectralSpeechGate::new(400.0);
        let voice = sine_pcm(440.0, 0.25, 48_000, 20);
        let mut detected = false;
        for _ in 0..4 {
            if gate.is_speech(&voice, 48_000, 1) {
                detected = true;
            }
        }
        assert!(detected, "expected vocal-band tone to trigger speech, prob={}", gate.last_prob());

        let silence = dc_pcm(0, 48_000, 20);
        for _ in 0..6 {
            gate.is_speech(&silence, 48_000, 1);
        }
        assert!(!gate.is_active(), "expected silence to release speech gate");
    }

    #[test]
    fn vad_mode_resolution() {
        assert_eq!(VadMode::from_config("energy", ""), VadMode::Energy);
        assert_eq!(VadMode::from_config("silero", ""), VadMode::SileroAdaptive);
        assert_eq!(
            VadMode::from_config("silero", "http://vad:8080"),
            VadMode::SileroHttp
        );
    }

    #[tokio::test]
    async fn http_silero_client_fails_open_when_unreachable() {
        let client = HttpSileroVadClient::new("http://127.0.0.1:1");
        let pcm = sine_pcm(440.0, 0.25, 16_000, 20);
        assert!(client.score_pcm(1, &pcm, 16_000, 1).await.is_none());
        // Second call immediately hits backoff without blocking.
        assert!(client.score_pcm(1, &pcm, 16_000, 1).await.is_none());
    }
}
