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
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;
use tokio::sync::{broadcast, mpsc, watch};

use crate::audio::PCM_FRAME_BYTES;
use crate::audio::mixer::{AudioMixer, MixerConfig, MixerStats};
use crate::player::ffmpeg::{
    StallAction, StallCheckInput, build_ffmpeg_args, build_ffmpeg_pipe_args, classify_stall,
    decide_stall_action, is_ytdlp_host_url, is_ytdlp_media_url, mid_track_stall_attempts,
    stall_action_for_url,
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
    audio_filter: Option<String>,
}

pub struct MediaEngine {
    mixer: Arc<Mutex<AudioMixer>>,
    allowed_roots: Vec<PathBuf>,
    paused: Arc<AtomicBool>,
    elapsed_ms: Arc<AtomicU64>,
    generation: AtomicU64,
    active: Mutex<Option<ActiveJob>>,
    icecast_stop: Mutex<Option<watch::Sender<bool>>>,
    events_tx: mpsc::UnboundedSender<PlayerEvent>,
    icecast_tx: broadcast::Sender<Vec<u8>>,
}

fn ytdlp_cookies_file() -> Option<PathBuf> {
    let raw = std::env::var("YTDLP_COOKIES_FILE").ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let path = PathBuf::from(trimmed);
    path.is_file().then_some(path)
}

fn cleanup_tmp_dir(dir: &Option<PathBuf>) {
    if let Some(d) = dir {
        let _ = std::fs::remove_dir_all(d);
    }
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
            icecast_stop: Mutex::new(None),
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
            if is_configured_librespot_url(trimmed) || is_ytdlp_media_url(trimmed) {
                return Ok(trimmed.to_string());
            }
            if is_ytdlp_host_url(trimmed) {
                return Err("unsupported media URL on yt-dlp host".into());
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
        crossfade_ms: u32,
    ) -> Result<(), String> {
        if source.trim().is_empty() {
            return Err("empty playback source".into());
        }
        let crossfade_frames = ((crossfade_ms as usize) / 20).min(100);
        self.stop_music_only("replaced", crossfade_frames);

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
                    audio_filter: audio_filter.clone(),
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
        self.stop_music_only("stopped", 0);
    }

    fn stop_music_only(&self, _reason: &str, crossfade_frames: usize) {
        self.generation.fetch_add(1, Ordering::SeqCst);
        let prev = self.active.lock().expect("active lock").take();
        if let Some(job) = prev {
            let _ = job.stop_tx.send(true);
        }
        self.paused.store(false, Ordering::SeqCst);
        self.elapsed_ms.store(0, Ordering::SeqCst);
        let mut mixer = self.mixer.lock().expect("mixer lock");
        if crossfade_frames > 0 {
            mixer.begin_crossfade(crossfade_frames);
        } else {
            mixer.clear_music();
        }
    }

    pub fn pause(&self) -> bool {
        let has_active = self.active.lock().expect("active lock").is_some();
        if has_active {
            self.paused.store(true, Ordering::SeqCst);
            self.mixer.lock().expect("mixer lock").set_music_paused(true);
        }
        has_active
    }

    pub fn resume(&self) -> bool {
        let has_active = self.active.lock().expect("active lock").is_some();
        if has_active {
            self.paused.store(false, Ordering::SeqCst);
            self.mixer
                .lock()
                .expect("mixer lock")
                .set_music_paused(false);
        }
        has_active
    }

    pub fn seek(self: &Arc<Self>, seconds: f64) -> Result<(), String> {
        let current = {
            let active = self.active.lock().expect("active lock");
            active
                .as_ref()
                .map(|j| (j.track_id.clone(), j.source.clone(), j.audio_filter.clone()))
        };
        let Some((track_id, source, audio_filter)) = current else {
            return Err("nothing is playing".into());
        };
        self.play(track_id, source, seconds.max(0.0), audio_filter, None, 0)
    }

    /// Start or stop an Icecast Ogg/Opus output stream fed from the master 48 kHz PCM tee.
    pub fn set_icecast(self: &Arc<Self>, url: Option<String>) -> Result<(), String> {
        if let Some(prev) = self.icecast_stop.lock().expect("icecast lock").take() {
            let _ = prev.send(true);
        }
        let Some(raw_url) = url.map(|u| u.trim().to_string()).filter(|u| !u.is_empty()) else {
            return Ok(());
        };
        let parsed = reqwest::Url::parse(&raw_url).map_err(|_| "invalid Icecast URL".to_string())?;
        if !matches!(parsed.scheme(), "icecast" | "http" | "https") || parsed.host_str().is_none() {
            return Err("Icecast URL must use icecast://, http://, or https://".into());
        }
        let (stop_tx, mut stop_rx) = watch::channel(false);
        *self.icecast_stop.lock().expect("icecast lock") = Some(stop_tx);
        let engine = Arc::clone(self);
        tokio::spawn(async move {
            let mut rx = engine.subscribe_pcm_tee();
            let silence = vec![0u8; PCM_FRAME_BYTES];
            while !*stop_rx.borrow() {
                let mut child = match Command::new("ffmpeg")
                    .args([
                        "-loglevel",
                        "error",
                        "-f",
                        "s16le",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        "-i",
                        "pipe:0",
                        "-c:a",
                        "libopus",
                        "-b:a",
                        "96k",
                        "-content_type",
                        "audio/ogg",
                        "-f",
                        "ogg",
                        &raw_url,
                    ])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .kill_on_drop(true)
                    .spawn()
                {
                    Ok(c) => c,
                    Err(e) => {
                        tracing::warn!(error = %e, "icecast ffmpeg spawn failed");
                        break;
                    }
                };
                if let Some(mut stdin) = child.stdin.take() {
                    loop {
                        tokio::select! {
                            _ = stop_rx.changed() => break,
                            res = tokio::time::timeout(Duration::from_millis(40), rx.recv()) => {
                                let frame = match res {
                                    Ok(Ok(f)) => f,
                                    Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
                                    Ok(Err(broadcast::error::RecvError::Closed)) => break,
                                    Err(_) => silence.clone(),
                                };
                                if stdin.write_all(&frame).await.is_err() {
                                    break;
                                }
                            }
                        }
                    }
                }
                let _ = child.kill().await;
                if *stop_rx.borrow() {
                    break;
                }
                tokio::select! {
                    _ = stop_rx.changed() => break,
                    _ = tokio::time::sleep(Duration::from_secs(3)) => {}
                }
            }
        });
        Ok(())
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
        let (volume, duck_volume, stats): (f64, f64, MixerStats) = {
            let m = self.mixer.lock().expect("mixer lock");
            (m.music_volume(), m.duck_volume(), m.stats())
        };
        PlaybackSnapshot {
            playing,
            paused: self.paused.load(Ordering::SeqCst),
            track_id,
            source,
            elapsed_ms: self.elapsed_ms.load(Ordering::SeqCst),
            volume,
            duck_volume,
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
        let mut ytdlp_child: Option<tokio::process::Child> = None;
        let mut ytdlp_tmp_dir: Option<PathBuf> = None;
        let child_res = if is_ytdlp_media_url(&source) {
            let tmp_dir =
                std::env::temp_dir().join(format!("mp-ytdlp-{}-{generation}", std::process::id()));
            if let Err(e) = std::fs::create_dir_all(&tmp_dir) {
                self.finish_job(
                    generation,
                    &track_id,
                    Err(format!("yt-dlp temp dir failed: {e}")),
                );
                return;
            }
            ytdlp_tmp_dir = Some(tmp_dir.clone());
            let mut yt_args: Vec<String> = vec![
                "--ignore-config".into(),
                "--no-playlist".into(),
                "--playlist-items".into(),
                "1".into(),
                "--quiet".into(),
                "--no-warnings".into(),
                "-f".into(),
                "bestaudio/best".into(),
            ];
            if let Some(cookies_path) = ytdlp_cookies_file() {
                yt_args.push("--cookies".into());
                yt_args.push(cookies_path.to_string_lossy().into_owned());
            }
            yt_args.extend(["-o".into(), "-".into(), "--".into(), source.clone()]);
            let mut yt = match Command::new("yt-dlp")
                .args(&yt_args)
                .current_dir(&tmp_dir)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .spawn()
            {
                Ok(c) => c,
                Err(e) => {
                    cleanup_tmp_dir(&ytdlp_tmp_dir);
                    self.finish_job(
                        generation,
                        &track_id,
                        Err(format!("yt-dlp spawn failed: {e}")),
                    );
                    return;
                }
            };
            let Some(yt_out) = yt.stdout.take() else {
                let _ = yt.kill().await;
                cleanup_tmp_dir(&ytdlp_tmp_dir);
                self.finish_job(generation, &track_id, Err("yt-dlp stdout missing".into()));
                return;
            };
            let Ok(owned_fd) = yt_out.into_owned_fd() else {
                let _ = yt.kill().await;
                cleanup_tmp_dir(&ytdlp_tmp_dir);
                self.finish_job(generation, &track_id, Err("yt-dlp pipe fd failed".into()));
                return;
            };
            ytdlp_child = Some(yt);
            let pipe_args =
                build_ffmpeg_pipe_args(seek_seconds, audio_filter.as_deref(), max_seconds);
            Command::new("ffmpeg")
                .args(&pipe_args)
                .stdin(Stdio::from(owned_fd))
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .spawn()
        } else {
            let args =
                build_ffmpeg_args(&source, seek_seconds, audio_filter.as_deref(), max_seconds);
            Command::new("ffmpeg")
                .args(&args)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .spawn()
        };

        let mut child = match child_res {
            Ok(c) => c,
            Err(e) => {
                if let Some(mut yt) = ytdlp_child {
                    let _ = yt.kill().await;
                }
                cleanup_tmp_dir(&ytdlp_tmp_dir);
                self.finish_job(generation, &track_id, Err(format!("ffmpeg spawn failed: {e}")));
                return;
            }
        };

        let Some(mut stdout) = child.stdout.take() else {
            if let Some(mut yt) = ytdlp_child {
                let _ = yt.kill().await;
            }
            let _ = child.kill().await;
            cleanup_tmp_dir(&ytdlp_tmp_dir);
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
                        break Ok("eof");
                    }
                    if !has_decoded && !*stop_rx.borrow() {
                        let ff_failed = tokio::time::timeout(Duration::from_millis(500), child.wait())
                            .await
                            .ok()
                            .and_then(Result::ok)
                            .is_some_and(|st| !st.success());
                        let yt_failed = if let Some(yt) = ytdlp_child.as_mut() {
                            tokio::time::timeout(Duration::from_millis(500), yt.wait())
                                .await
                                .ok()
                                .and_then(Result::ok)
                                .is_some_and(|st| !st.success())
                        } else {
                            false
                        };
                        if ff_failed || yt_failed {
                            break Err("media decoder produced no audio".into());
                        }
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

        if let Some(mut yt) = ytdlp_child {
            let _ = yt.kill().await;
        }
        let _ = child.kill().await;
        cleanup_tmp_dir(&ytdlp_tmp_dir);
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

        assert!(
            engine
                .validate_source("https://x.com/mariachong/status/2133750658230878334")
                .await
                .is_ok()
        );
        assert!(
            engine
                .validate_source("https://artist.bandcamp.com/track/some-song")
                .await
                .is_ok()
        );
        assert!(
            engine
                .validate_source("https://x.com:8080/user/status/123")
                .await
                .is_err()
        );
        assert!(engine.validate_source("https://x.com/home").await.is_err());

        let _ = fs::remove_dir_all(&tmp);
    }

    fn minimal_wav_bytes(sample_rate: u32, num_samples: usize) -> Vec<u8> {
        let data_bytes = (num_samples * 2) as u32;
        let riff_size = 36 + data_bytes;
        let mut out = Vec::with_capacity(44 + data_bytes as usize);
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&riff_size.to_le_bytes());
        out.extend_from_slice(b"WAVEfmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes()); // PCM
        out.extend_from_slice(&1u16.to_le_bytes()); // mono
        out.extend_from_slice(&sample_rate.to_le_bytes());
        out.extend_from_slice(&(sample_rate * 2).to_le_bytes());
        out.extend_from_slice(&2u16.to_le_bytes());
        out.extend_from_slice(&16u16.to_le_bytes());
        out.extend_from_slice(b"data");
        out.extend_from_slice(&data_bytes.to_le_bytes());
        for i in 0..num_samples {
            let sample: i16 = if (i / 48) % 2 == 0 { 4000 } else { -4000 };
            out.extend_from_slice(&sample.to_le_bytes());
        }
        out
    }

    #[tokio::test]
    async fn play_emits_track_ended_for_valid_wav_and_track_error_for_corrupt_file() {
        if std::process::Command::new("ffmpeg")
            .arg("-version")
            .output()
            .is_err()
        {
            return;
        }
        let tmp = std::env::temp_dir().join(format!(
            "mp-media-play-test-{}",
            std::process::id()
        ));
        let music = tmp.join("music");
        let good = music.join("good.wav");
        let bad = music.join("bad.wav");
        fs::create_dir_all(&music).unwrap();
        fs::write(&good, minimal_wav_bytes(48_000, 9_600)).unwrap(); // 200 ms
        fs::write(&bad, b"not-a-valid-audio-file").unwrap();

        let (engine, mut rx) = MediaEngine::new(vec![music], MixerConfig::default());

        engine
            .play(
                "local:good.wav".into(),
                good.to_string_lossy().into_owned(),
                0.0,
                None,
                None,
                0,
            )
            .unwrap();

        let mut saw_started = false;
        let mut saw_ended = false;
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if let Ok(Some(ev)) = tokio::time::timeout(Duration::from_millis(200), rx.recv()).await {
                match ev {
                    PlayerEvent::TrackStarted { track_id, .. } if track_id == "local:good.wav" => {
                        saw_started = true;
                    }
                    PlayerEvent::TrackEnded { track_id, .. } if track_id == "local:good.wav" => {
                        saw_ended = true;
                        break;
                    }
                    PlayerEvent::TrackError { error, .. } => panic!("unexpected error: {error}"),
                    _ => {}
                }
            }
        }
        assert!(saw_started, "expected TrackStarted for good.wav");
        assert!(saw_ended, "expected TrackEnded for good.wav");
        assert!(engine.snapshot().bus_a_frames > 0, "expected decoded Bus A frames");

        engine
            .play(
                "local:bad.wav".into(),
                bad.to_string_lossy().into_owned(),
                0.0,
                None,
                None,
                0,
            )
            .unwrap();

        let mut saw_error = false;
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if let Ok(Some(ev)) = tokio::time::timeout(Duration::from_millis(200), rx.recv()).await {
                match ev {
                    PlayerEvent::TrackError { track_id, .. } if track_id == "local:bad.wav" => {
                        saw_error = true;
                        break;
                    }
                    PlayerEvent::TrackEnded { track_id, .. } if track_id == "local:bad.wav" => {
                        panic!("corrupt file should emit TrackError, not TrackEnded");
                    }
                    _ => {}
                }
            }
        }
        assert!(saw_error, "expected TrackError for corrupt bad.wav");

        let _ = fs::remove_dir_all(&tmp);
    }
}
