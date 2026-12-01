// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! `MediaEngine`: feeds `ffmpeg` 48 kHz stereo PCM into `AudioMixer` Bus A,
//! enforces local path containment + SSRF `url_guard`, and coordinates Bus B voice mixing.

use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Serialize;
use tokio::io::AsyncReadExt;
use tokio::process::Command;
use tokio::sync::{broadcast, mpsc, watch};

use crate::audio::PCM_FRAME_BYTES;
use crate::audio::mixer::{AudioMixer, MixerConfig, MixerStats};
use crate::player::ffmpeg::{
    StallAction, StallCheckInput, build_ffmpeg_args, classify_stall, decide_stall_action,
    mid_track_stall_attempts, stall_action_for_url,
};
use crate::player::url_guard::{is_configured_librespot_url, resolve_safe_playback_url_async};

#[derive(Debug, Clone, Serialize)]
pub struct PlaybackSnapshot {
    pub playing: bool,
    pub paused: bool,
    pub track_id: Option<String>,
    pub source: Option<String>,
    pub elapsed_ms: u64,
    pub volume: f64,
    pub duck_volume: f64,
    pub duck_active: bool,
    pub bus_a_frames: usize,
    pub bus_b_frames: usize,
}

#[derive(Debug, Clone, Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum PlayerEvent {
    TrackStarted {
        track_id: String,
        source: String,
    },
    TrackEnded {
        track_id: String,
        reason: String,
    },
    TrackError {
        track_id: String,
        error: String,
    },
}

struct ActiveJob {
    generation: u64,
    stop_tx: watch::Sender<bool>,
    source: String,
    track_id: String,
}

pub struct MediaEngine {
    mixer: Arc<Mutex<AudioMixer>>,
    allowed_roots: Vec<PathBuf>,
    paused: Arc<AtomicBool>,
    elapsed_ms: Arc<AtomicU64>,
    generation: AtomicU64,
    active: Mutex<Option<ActiveJob>>,
    events_tx: mpsc::UnboundedSender<PlayerEvent>,
    icecast_tx: broadcast::Sender<Vec<u8>>,
}

impl MediaEngine {
    pub fn new(
        allowed_roots: Vec<PathBuf>,
        config: MixerConfig,
    ) -> (Arc<Self>, mpsc::UnboundedReceiver<PlayerEvent>) {
        let (events_tx, events_rx) = mpsc::unbounded_channel();
        let (icecast_tx, _) = broadcast::channel(64);
        let engine = Arc::new(Self {
            mixer: Arc::new(Mutex::new(AudioMixer::new(config))),
            allowed_roots,
            paused: Arc::new(AtomicBool::new(false)),
            elapsed_ms: Arc::new(AtomicU64::new(0)),
            generation: AtomicU64::new(0),
            active: Mutex::new(None),
            events_tx,
            icecast_tx,
        });
        (engine, events_rx)
    }

    pub fn mixer(&self) -> Arc<Mutex<AudioMixer>> {
        Arc::clone(&self.mixer)
    }

    pub fn subscribe_pcm_tee(&self) -> broadcast::Receiver<Vec<u8>> {
        self.icecast_tx.subscribe()
    }

    pub fn publish_tee_frame(&self, frame: &[u8]) {
        if self.icecast_tx.receiver_count() > 0 {
            let _ = self.icecast_tx.send(frame.to_vec());
        }
    }

    /// Resolve and validate a playback source asynchronously:
    /// - `http://` / `https://` -> validated via async SSRF + redirect guard, returning the final URL.
    /// - Local path -> canonicalized and verified to reside inside one of `allowed_roots`.
    pub async fn validate_source(&self, source: &str) -> Result<String, String> {
        let trimmed = source.trim();
        if trimmed.is_empty() {
            return Err("empty playback source".into());
        }
        if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
            if is_configured_librespot_url(trimmed) {
                return Ok(trimmed.to_string());
            }
            return resolve_safe_playback_url_async(trimmed)
                .await
                .ok_or_else(|| "SSRF guard rejected playback URL".to_string());
        }
        let candidate = PathBuf::from(trimmed);
        let allowed_roots = self.allowed_roots.clone();
        tokio::task::spawn_blocking(move || {
            let canonical = candidate
                .canonicalize()
                .map_err(|e| format!("local file unreadable: {e}"))?;
            if !canonical.is_file() {
                return Err("local path is not a regular file".into());
            }
            let allowed = allowed_roots.iter().any(|root| {
                root.canonicalize()
                    .ok()
                    .is_some_and(|r| canonical.starts_with(&r))
            });
            if !allowed {
                return Err("local path outside allowed media directories".into());
            }
            Ok(canonical.to_string_lossy().into_owned())
        })
        .await
        .map_err(|e| format!("path validation task failed: {e}"))?
    }

    pub fn play(
        self: &Arc<Self>,
        track_id: String,
        source: String,
        seek_seconds: f64,
        audio_filter: Option<String>,
        max_seconds: Option<f64>,
    ) -> Result<(), String> {
        if source.trim().is_empty() {
            return Err("empty playback source".into());
        }
        self.stop_music_only("replaced");

        let generation = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        let (stop_tx, stop_rx) = watch::channel(false);
        let seek_clamped = seek_seconds.max(0.0);
        self.paused.store(false, Ordering::SeqCst);
        self.elapsed_ms
            .store((seek_clamped * 1000.0) as u64, Ordering::SeqCst);

        let engine = Arc::clone(self);
        tokio::spawn(async move {
            let safe_source = match engine.validate_source(&source).await {
                Ok(s) => s,
                Err(error) => {
                    if engine.generation.load(Ordering::SeqCst) == generation {
                        let _ = engine
                            .events_tx
                            .send(PlayerEvent::TrackError { track_id, error });
                    }
                    return;
                }
            };

            {
                let mut active = engine.active.lock().expect("active lock");
                if engine.generation.load(Ordering::SeqCst) != generation {
                    return;
                }
                *active = Some(ActiveJob {
                    generation,
                    stop_tx,
                    source: safe_source.clone(),
                    track_id: track_id.clone(),
                });
            }

            let _ = engine.events_tx.send(PlayerEvent::TrackStarted {
                track_id: track_id.clone(),
                source: safe_source.clone(),
            });

            engine
                .run_ffmpeg_feeder(
                    generation,
                    track_id,
                    safe_source,
                    seek_clamped,
                    audio_filter,
                    max_seconds,
                    stop_rx,
                )
                .await;
        });
        Ok(())
    }

    pub fn stop(&self) {
        self.stop_music_only("stopped");
    }

    fn stop_music_only(&self, _reason: &str) {
        self.generation.fetch_add(1, Ordering::SeqCst);
        let prev = self.active.lock().expect("active lock").take();
        if let Some(job) = prev {
            let _ = job.stop_tx.send(true);
        }
        self.paused.store(false, Ordering::SeqCst);
        self.elapsed_ms.store(0, Ordering::SeqCst);
        self.mixer.lock().expect("mixer lock").clear_music();
    }

    pub fn pause(&self) -> bool {
        let has_active = self.active.lock().expect("active lock").is_some();
        if has_active {
            self.paused.store(true, Ordering::SeqCst);
        }
        has_active
    }

    pub fn resume(&self) -> bool {
        let has_active = self.active.lock().expect("active lock").is_some();
        if has_active {
            self.paused.store(false, Ordering::SeqCst);
        }
        has_active
    }

    pub fn seek(self: &Arc<Self>, seconds: f64) -> Result<(), String> {
        let current = {
            let active = self.active.lock().expect("active lock");
            active
                .as_ref()
                .map(|j| (j.track_id.clone(), j.source.clone()))
        };
        let Some((track_id, source)) = current else {
            return Err("nothing is playing".into());
        };
        self.play(track_id, source, seconds.max(0.0), None, None)
    }

    pub fn set_volume(&self, pct: f64) {
        self.mixer.lock().expect("mixer lock").set_music_volume(pct);
    }

    pub fn set_duck(&self, active: bool, duck_pct: Option<f64>) {
        let mut m = self.mixer.lock().expect("mixer lock");
        if let Some(pct) = duck_pct {
            m.set_duck_volume(pct);
        }
        m.set_explicit_duck(active);
    }

    pub fn push_voice_pcm(
        &self,
        utterance_id: u32,
        sample_rate: u32,
        channels: u32,
        pcm: &[u8],
    ) -> Result<usize, String> {
        self.mixer
            .lock()
            .expect("mixer lock")
            .push_voice_pcm(utterance_id, sample_rate, channels, pcm)
            .map_err(|e| e.to_string())
    }

    pub fn finish_voice_utterance(&self, utterance_id: u32) {
        self.mixer
            .lock()
            .expect("mixer lock")
            .finish_voice_utterance(utterance_id);
    }

    pub fn flush_voice(&self) {
        self.mixer.lock().expect("mixer lock").flush_voice();
    }

    pub fn snapshot(&self) -> PlaybackSnapshot {
        let (playing, track_id, source) = {
            let active = self.active.lock().expect("active lock");
            match active.as_ref() {
                Some(j) => (true, Some(j.track_id.clone()), Some(j.source.clone())),
                None => (false, None, None),
            }
        };
        let (volume, stats): (f64, MixerStats) = {
            let m = self.mixer.lock().expect("mixer lock");
            (m.music_volume(), m.stats())
        };
        PlaybackSnapshot {
            playing,
            paused: self.paused.load(Ordering::SeqCst),
            track_id,
            source,
            elapsed_ms: self.elapsed_ms.load(Ordering::SeqCst),
            volume,
            duck_volume: 15.0,
            duck_active: stats.duck_progress > 0.01,
            bus_a_frames: stats.bus_a_frames,
            bus_b_frames: stats.bus_b_frames,
        }
    }

    #[allow(clippy::too_many_arguments)]
    async fn run_ffmpeg_feeder(
        self: Arc<Self>,
        generation: u64,
        track_id: String,
        source: String,
        seek_seconds: f64,
        audio_filter: Option<String>,
        max_seconds: Option<f64>,
        mut stop_rx: watch::Receiver<bool>,
    ) {
        let args = build_ffmpeg_args(&source, seek_seconds, audio_filter.as_deref(), max_seconds);
        let mut child = match Command::new("ffmpeg")
            .args(&args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
        {
            Ok(c) => c,
            Err(e) => {
                self.finish_job(generation, &track_id, Err(format!("ffmpeg spawn failed: {e}")));
                return;
            }
        };

        let Some(mut stdout) = child.stdout.take() else {
            self.finish_job(generation, &track_id, Err("ffmpeg stdout missing".into()));
            return;
        };

        let mut buf = vec![0u8; PCM_FRAME_BYTES];
        let mut filled = 0usize;
        let started = Instant::now();
        let mut has_decoded = false;
        let mut empty_attempts = 0u32;
        let mid_attempts = mid_track_stall_attempts(&source);

        let outcome: Result<&'static str, String> = loop {
            if *stop_rx.borrow() {
                break Ok("stopped");
            }
            if self.paused.load(Ordering::SeqCst) {
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_millis(25)) => continue,
                    _ = stop_rx.changed() => continue,
                }
            }

            let has_cap = self.mixer.lock().expect("mixer lock").bus_a_has_capacity();
            if !has_cap {
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_millis(10)) => continue,
                    _ = stop_rx.changed() => continue,
                }
            }

            let read_res = tokio::select! {
                r = tokio::time::timeout(Duration::from_millis(50), stdout.read(&mut buf[filled..])) => r,
                _ = stop_rx.changed() => break Ok("stopped"),
            };

            match read_res {
                Ok(Ok(0)) => {
                    if filled > 0 {
                        buf[filled..PCM_FRAME_BYTES].fill(0);
                        self.mixer.lock().expect("mixer lock").push_music_frame(&buf);
                    }
                    break Ok("eof");
                }
                Ok(Ok(n)) => {
                    filled += n;
                    empty_attempts = 0;
                    if filled == PCM_FRAME_BYTES {
                        has_decoded = true;
                        self.mixer.lock().expect("mixer lock").push_music_frame(&buf);
                        self.elapsed_ms.fetch_add(20, Ordering::Relaxed);
                        filled = 0;
                    }
                }
                Ok(Err(e)) => break Err(format!("ffmpeg read error: {e}")),
                Err(_) => {
                    empty_attempts = empty_attempts.saturating_add(1);
                    let verdict = classify_stall(StallCheckInput {
                        empty_frame_attempts: empty_attempts,
                        near_end_attempts: 40,
                        mid_track_attempts: mid_attempts,
                        is_near_end: false,
                        wall_elapsed_sec: started.elapsed().as_secs_f64(),
                        has_decoded_audio: has_decoded,
                    });
                    let action = stall_action_for_url(
                        decide_stall_action(verdict, 0, 100.0, true),
                        &source,
                    );
                    if action == StallAction::End {
                        break Err("ffmpeg audio stall".into());
                    }
                }
            }
        };

        let _ = child.kill().await;
        self.finish_job(generation, &track_id, outcome);
    }

    fn finish_job(&self, generation: u64, track_id: &str, outcome: Result<&'static str, String>) {
        let mut active = self.active.lock().expect("active lock");
        let is_current = active.as_ref().is_some_and(|j| j.generation == generation);
        if is_current {
            *active = None;
        }
        drop(active);

        if !is_current {
            return;
        }
        match outcome {
            Ok("stopped") => {}
            Ok(reason) => {
                let _ = self.events_tx.send(PlayerEvent::TrackEnded {
                    track_id: track_id.to_string(),
                    reason: reason.to_string(),
                });
            }
            Err(error) => {
                let _ = self.events_tx.send(PlayerEvent::TrackError {
                    track_id: track_id.to_string(),
                    error,
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[tokio::test]
    async fn validate_source_blocks_traversal_and_private_urls() {
        let tmp = std::env::temp_dir().join(format!("mp-media-test-{}", std::process::id()));
        let music = tmp.join("music");
        let outside = tmp.join("secret.txt");
        let inside = music.join("track.mp3");
        fs::create_dir_all(&music).unwrap();
        fs::write(&outside, b"nope").unwrap();
        fs::write(&inside, b"mp3").unwrap();

        let (engine, _rx) = MediaEngine::new(vec![music.clone()], MixerConfig::default());
        assert!(engine.validate_source(inside.to_str().unwrap()).await.is_ok());
        assert!(engine.validate_source(outside.to_str().unwrap()).await.is_err());
        assert!(
            engine
                .validate_source("http://127.0.0.1:11434/api")
                .await
                .is_err()
        );
        assert!(
            engine
                .validate_source("http://169.254.169.254/latest")
                .await
                .is_err()
        );
        assert!(engine.validate_source("file:///etc/passwd").await.is_err());

        let _ = fs::remove_dir_all(&tmp);
    }
}
