// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! R-R6 — Optional Icecast live PCM tee.
//! Forks decoded 48 kHz stereo s16le PCM frames off AudioPlayer into a non-blocking
//! bounded queue fed to an `ffmpeg` subprocess publishing to an Icecast mount.
//! Fail-open: a dead/stalled Icecast server drops frames instead of blocking TeamSpeak audio.

use std::io::Write;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};

use mp_config::IcecastConfig;

#[derive(Debug, Clone, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct IcecastStatus {
    pub enabled: bool,
    pub active: bool,
    pub format: String,
    pub mount_url: String,
    pub dropped_frames: u64,
    pub last_error: Option<String>,
}

pub fn validate_icecast_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("Icecast mountUrl is empty".into());
    }
    let lower = trimmed.to_ascii_lowercase();
    let rest = if let Some(r) = lower.strip_prefix("icecast://") {
        r
    } else if let Some(r) = lower.strip_prefix("http://") {
        r
    } else if let Some(r) = lower.strip_prefix("https://") {
        r
    } else {
        return Err("Icecast mountUrl must start with icecast://, http://, or https://".into());
    };
    let Some((authority, path)) = rest.split_once('/') else {
        return Err("Icecast mountUrl must include a mount path (e.g. /stream.mp3)".into());
    };
    let host_part = authority.rsplit('@').next().unwrap_or("");
    if host_part.trim().is_empty() || path.trim().is_empty() {
        return Err("Icecast mountUrl missing host or mount path".into());
    }
    Ok(trimmed.to_string())
}

/// Mask embedded credentials (`icecast://source:secret@host/mount` → `icecast://source:***@host/mount`).
pub fn redact_icecast_url(raw: &str) -> String {
    let trimmed = raw.trim();
    let Some(scheme_end) = trimmed.find("://") else {
        return trimmed.to_string();
    };
    let after_scheme = &trimmed[scheme_end + 3..];
    let path_idx = after_scheme.find('/').unwrap_or(after_scheme.len());
    let authority = &after_scheme[..path_idx];
    let rest = &after_scheme[path_idx..];
    let Some((userinfo, host)) = authority.rsplit_once('@') else {
        return trimmed.to_string();
    };
    let user = userinfo.split(':').next().unwrap_or("source");
    format!("{}://{user}:***@{host}{rest}", &trimmed[..scheme_end])
}

pub fn build_icecast_ffmpeg_args(mount_url: &str, format: &str) -> Vec<String> {
    let fmt = format.trim().to_ascii_lowercase();
    let mut args = vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-f".into(),
        "s16le".into(),
        "-ar".into(),
        "48000".into(),
        "-ac".into(),
        "2".into(),
        "-i".into(),
        "pipe:0".into(),
    ];
    match fmt.as_str() {
        "ogg" => {
            args.extend([
                "-c:a".into(),
                "libvorbis".into(),
                "-b:a".into(),
                "192k".into(),
                "-content_type".into(),
                "application/ogg".into(),
                "-f".into(),
                "ogg".into(),
            ]);
        }
        "opus" => {
            args.extend([
                "-c:a".into(),
                "libopus".into(),
                "-b:a".into(),
                "128k".into(),
                "-content_type".into(),
                "application/ogg".into(),
                "-f".into(),
                "ogg".into(),
            ]);
        }
        _ => {
            args.extend([
                "-c:a".into(),
                "libmp3lame".into(),
                "-b:a".into(),
                "192k".into(),
                "-content_type".into(),
                "audio/mpeg".into(),
                "-f".into(),
                "mp3".into(),
            ]);
        }
    }
    args.push(mount_url.to_string());
    args
}

struct RunningTee {
    tx: std::sync::mpsc::SyncSender<Vec<u8>>,
    url: String,
    format: String,
}

pub struct IcecastTee {
    enabled: AtomicBool,
    active: Arc<AtomicBool>,
    dropped: AtomicU64,
    last_error: Arc<RwLock<Option<String>>>,
    mount_url_redacted: RwLock<String>,
    format: RwLock<String>,
    running: Mutex<Option<RunningTee>>,
}

impl Default for IcecastTee {
    fn default() -> Self {
        Self::new()
    }
}

impl IcecastTee {
    pub fn new() -> Self {
        Self {
            enabled: AtomicBool::new(false),
            active: Arc::new(AtomicBool::new(false)),
            dropped: AtomicU64::new(0),
            last_error: Arc::new(RwLock::new(None)),
            mount_url_redacted: RwLock::new(String::new()),
            format: RwLock::new("mp3".into()),
            running: Mutex::new(None),
        }
    }

    pub fn configure(&self, cfg: &IcecastConfig) {
        let fmt = if cfg.format.trim().is_empty() {
            "mp3".to_string()
        } else {
            cfg.format.trim().to_ascii_lowercase()
        };
        *self.format.write().unwrap_or_else(|e| e.into_inner()) = fmt.clone();
        *self
            .mount_url_redacted
            .write()
            .unwrap_or_else(|e| e.into_inner()) = redact_icecast_url(&cfg.mount_url);

        if !cfg.enabled || cfg.mount_url.trim().is_empty() {
            self.enabled.store(false, Ordering::SeqCst);
            self.stop();
            return;
        }
        self.enabled.store(true, Ordering::SeqCst);
        let validated = match validate_icecast_url(&cfg.mount_url) {
            Ok(u) => u,
            Err(e) => {
                *self.last_error.write().unwrap_or_else(|e| e.into_inner()) = Some(e);
                self.stop();
                return;
            }
        };
        let mut guard = self.running.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(cur) = guard.as_ref()
            && cur.url == validated
            && cur.format == fmt
            && self.active.load(Ordering::SeqCst)
        {
            return;
        }
        // Drop previous sender to close old ffmpeg stdin cleanly.
        guard.take();
        self.active.store(false, Ordering::SeqCst);

        let (tx, rx) = std::sync::mpsc::sync_channel::<Vec<u8>>(64);
        let active = Arc::clone(&self.active);
        let last_error = Arc::clone(&self.last_error);
        let args = build_icecast_ffmpeg_args(&validated, &fmt);
        let redacted = redact_icecast_url(&validated);

        if std::thread::Builder::new()
            .name("mp-icecast-tee".into())
            .spawn(move || {
                let mut child = match Command::new("ffmpeg")
                    .args(&args)
                    .stdin(Stdio::piped())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
                {
                    Ok(c) => c,
                    Err(e) => {
                        *last_error.write().unwrap_or_else(|e| e.into_inner()) =
                            Some(format!("ffmpeg spawn failed: {e}"));
                        return;
                    }
                };
                let Some(mut stdin) = child.stdin.take() else {
                    let _ = child.kill();
                    let _ = child.wait();
                    return;
                };
                active.store(true, Ordering::SeqCst);
                *last_error.write().unwrap_or_else(|e| e.into_inner()) = None;
                tracing::info!(mount = %redacted, "icecast tee started");
                while let Ok(pcm) = rx.recv() {
                    if let Err(e) = stdin.write_all(&pcm) {
                        *last_error.write().unwrap_or_else(|e| e.into_inner()) =
                            Some(format!("icecast pipe write failed: {e}"));
                        break;
                    }
                }
                drop(stdin);
                let _ = child.kill();
                let _ = child.wait();
                active.store(false, Ordering::SeqCst);
                tracing::info!(mount = %redacted, "icecast tee stopped");
            })
            .is_ok()
        {
            *guard = Some(RunningTee {
                tx,
                url: validated,
                format: fmt,
            });
        }
    }

    pub fn stop(&self) {
        self.running.lock().unwrap_or_else(|e| e.into_inner()).take();
        self.active.store(false, Ordering::SeqCst);
    }

    /// Non-blocking PCM handoff from the 20 ms frame thread.
    pub fn push_pcm(&self, pcm: &[u8]) {
        if !self.enabled.load(Ordering::Relaxed) || !self.active.load(Ordering::Relaxed) {
            return;
        }
        let guard = self.running.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(run) = guard.as_ref()
            && run.tx.try_send(pcm.to_vec()).is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn status(&self) -> IcecastStatus {
        IcecastStatus {
            enabled: self.enabled.load(Ordering::SeqCst),
            active: self.active.load(Ordering::SeqCst),
            format: self
                .format
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .clone(),
            mount_url: self
                .mount_url_redacted
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .clone(),
            dropped_frames: self.dropped.load(Ordering::Relaxed),
            last_error: self
                .last_error
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .clone(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_and_redacts_icecast_urls() {
        assert!(validate_icecast_url("icecast://source:hackme@radio.local:8000/live.mp3").is_ok());
        assert!(validate_icecast_url("https://stream.example.org/mount.ogg").is_ok());
        assert!(validate_icecast_url("ftp://bad/mount").is_err());
        assert!(validate_icecast_url("http://radio.local:8000").is_err());
        assert_eq!(
            redact_icecast_url("icecast://source:supersecret@radio.local:8000/live.mp3"),
            "icecast://source:***@radio.local:8000/live.mp3"
        );
        assert_eq!(
            redact_icecast_url("http://radio.local:8000/live.mp3"),
            "http://radio.local:8000/live.mp3"
        );
    }

    #[test]
    fn builds_ffmpeg_args_for_mp3_ogg_opus() {
        let mp3 = build_icecast_ffmpeg_args("icecast://host/s.mp3", "mp3");
        assert!(mp3.contains(&"libmp3lame".to_string()));
        let ogg = build_icecast_ffmpeg_args("icecast://host/s.ogg", "ogg");
        assert!(ogg.contains(&"libvorbis".to_string()));
        let opus = build_icecast_ffmpeg_args("icecast://host/s.opus", "opus");
        assert!(opus.contains(&"libopus".to_string()));
    }
}
