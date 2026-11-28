// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! ACE-Step HTTP adapter client (`services/ace-step-adapter/server.py`).
//! Single owner for `!generate`, `/api/bot/ace-step/*`, and MCP `generate_music`.

use std::collections::HashMap;
use std::path::{Component, Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

use crate::station::MusicStation;
use crate::track::{QueueSource, QueuedSong};

const MAX_AUDIO_BYTES: usize = 100 * 1024 * 1024;
const USER_COOLDOWN_SECS: u64 = 30;
const POLL_INTERVAL_MS: u64 = 500;

#[derive(Debug, Clone)]
pub struct AceStepSettings {
    pub enabled: bool,
    pub url: String,
    pub auto_fill: bool,
    pub timeout_ms: u64,
    pub output_dir: String,
    pub max_files: usize,
}

impl Default for AceStepSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            url: String::new(),
            auto_fill: false,
            timeout_ms: 300_000,
            output_dir: "generated/ace-step".into(),
            max_files: 40,
        }
    }
}

#[derive(Debug, Clone)]
pub struct AceStepStatus {
    pub configured: bool,
    pub available: bool,
    pub busy: bool,
    pub url: String,
    pub auto_fill: bool,
    pub engine: String,
    pub mock: Option<bool>,
    pub worker_configured: Option<bool>,
    pub error: Option<String>,
}

impl AceStepStatus {
    pub fn to_json(&self) -> Value {
        let mut obj = json!({
            "configured": self.configured,
            "available": self.available,
            "busy": self.busy,
            "url": self.url,
            "autoFill": self.auto_fill,
            "engine": self.engine,
        });
        if let Some(m) = self.mock {
            obj["mock"] = json!(m);
        }
        if let Some(w) = self.worker_configured {
            obj["workerConfigured"] = json!(w);
        }
        if let Some(e) = &self.error {
            obj["error"] = json!(e);
        }
        obj
    }
}

#[derive(Debug, Clone)]
pub struct AceStepJob {
    pub id: String,
    pub status: String,
    pub path: Option<String>,
    pub error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct GeneratedTrack {
    pub job_id: String,
    pub path: PathBuf,
    pub track_id: Option<String>,
    pub title: String,
}

pub struct AceStepClient {
    base_url: String,
    timeout: Duration,
    http: reqwest::Client,
}

impl AceStepClient {
    pub fn new(base_url: &str, timeout: Duration) -> Result<Self, String> {
        let clean = validate_base_url(base_url)?;
        let http = reqwest::Client::builder()
            .timeout(timeout.min(Duration::from_secs(60)))
            .build()
            .map_err(|e| format!("ACE-Step HTTP client error: {e}"))?;
        Ok(Self {
            base_url: clean,
            timeout,
            http,
        })
    }

    pub async fn health(&self) -> Result<Value, String> {
        let url = format!("{}/health", self.base_url);
        let res = self
            .http
            .get(&url)
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|e| format!("ACE-Step unreachable: {e}"))?;
        if !res.status().is_success() {
            return Err(format!("ACE-Step health HTTP {}", res.status()));
        }
        res.json::<Value>()
            .await
            .map_err(|e| format!("ACE-Step health JSON error: {e}"))
    }

    pub async fn submit(
        &self,
        prompt: &str,
        duration_sec: u32,
        seed: Option<u64>,
        lyrics: Option<&str>,
        tags: Option<&str>,
    ) -> Result<AceStepJob, String> {
        let url = format!("{}/v1/generate", self.base_url);
        let mut body = json!({
            "prompt": prompt,
            "durationSec": duration_sec.clamp(5, 600),
        });
        if let Some(s) = seed {
            body["seed"] = json!(s);
        }
        if let Some(l) = lyrics.filter(|s| !s.trim().is_empty()) {
            body["lyrics"] = json!(l);
        }
        if let Some(t) = tags.filter(|s| !s.trim().is_empty()) {
            body["tags"] = json!(t);
        }
        let res = self
            .http
            .post(&url)
            .json(&body)
            .timeout(Duration::from_secs(30))
            .send()
            .await
            .map_err(|e| format!("ACE-Step submit failed: {e}"))?;
        let status = res.status();
        let data: Value = res.json().await.unwrap_or_else(|_| json!({}));
        if !status.is_success() {
            let err = data
                .get("error")
                .and_then(|v| v.as_str())
                .unwrap_or("upstream error");
            return Err(format!("ACE-Step rejected job ({status}): {err}"));
        }
        parse_job(&data)
    }

    pub async fn get_job(&self, job_id: &str) -> Result<AceStepJob, String> {
        if !is_safe_job_id(job_id) {
            return Err("invalid ACE-Step job id".into());
        }
        let url = format!("{}/v1/jobs/{job_id}", self.base_url);
        let res = self
            .http
            .get(&url)
            .timeout(Duration::from_secs(15))
            .send()
            .await
            .map_err(|e| format!("ACE-Step poll failed: {e}"))?;
        if !res.status().is_success() {
            return Err(format!("ACE-Step job status HTTP {}", res.status()));
        }
        let data: Value = res
            .json()
            .await
            .map_err(|e| format!("ACE-Step job JSON error: {e}"))?;
        parse_job(&data)
    }

    pub async fn download_audio(&self, job_id: &str) -> Result<Vec<u8>, String> {
        if !is_safe_job_id(job_id) {
            return Err("invalid ACE-Step job id".into());
        }
        let url = format!("{}/v1/jobs/{job_id}/audio", self.base_url);
        let res = self
            .http
            .get(&url)
            .timeout(Duration::from_secs(60))
            .send()
            .await
            .map_err(|e| format!("ACE-Step download failed: {e}"))?;
        if !res.status().is_success() {
            return Err(format!("ACE-Step audio download HTTP {}", res.status()));
        }
        let bytes = res
            .bytes()
            .await
            .map_err(|e| format!("ACE-Step audio read failed: {e}"))?;
        if bytes.is_empty() {
            return Err("ACE-Step returned empty audio payload".into());
        }
        if bytes.len() > MAX_AUDIO_BYTES {
            return Err(format!(
                "ACE-Step audio exceeds {} MiB limit",
                MAX_AUDIO_BYTES / (1024 * 1024)
            ));
        }
        Ok(bytes.to_vec())
    }

    pub async fn wait_for_job(&self, job_id: &str) -> Result<AceStepJob, String> {
        let deadline = Instant::now() + self.timeout.max(Duration::from_secs(5));
        loop {
            let job = self.get_job(job_id).await?;
            match job.status.as_str() {
                "done" => return Ok(job),
                "error" => {
                    return Err(job
                        .error
                        .unwrap_or_else(|| "ACE-Step job failed".to_string()));
                }
                _ => {}
            }
            if Instant::now() >= deadline {
                return Err("ACE-Step generation timed out".into());
            }
            tokio::time::sleep(Duration::from_millis(POLL_INTERVAL_MS)).await;
        }
    }
}

/// Process-wide ACE-Step coordinator (settings + concurrency lock + per-user cooldown).
pub struct AceStepRuntime {
    settings: std::sync::RwLock<AceStepSettings>,
    busy: AtomicBool,
    cooldowns: Mutex<HashMap<String, Instant>>,
}

impl Default for AceStepRuntime {
    fn default() -> Self {
        Self::new()
    }
}

impl AceStepRuntime {
    pub fn new() -> Self {
        Self {
            settings: std::sync::RwLock::new(AceStepSettings::default()),
            busy: AtomicBool::new(false),
            cooldowns: Mutex::new(HashMap::new()),
        }
    }

    pub fn settings(&self) -> AceStepSettings {
        self.settings
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    pub fn apply_settings(&self, next: AceStepSettings) {
        *self.settings.write().unwrap_or_else(|e| e.into_inner()) = next;
    }

    pub fn is_busy(&self) -> bool {
        self.busy.load(Ordering::SeqCst)
    }

    pub async fn status_current(&self) -> AceStepStatus {
        let cfg = self.settings();
        self.status(&cfg).await
    }

    pub async fn generate_current(
        &self,
        station: &MusicStation,
        raw_args: &str,
        invoker: &str,
    ) -> Result<GeneratedTrack, String> {
        let cfg = self.settings();
        self.generate_and_queue(&cfg, station, raw_args, invoker)
            .await
    }

    pub async fn status(&self, cfg: &AceStepSettings) -> AceStepStatus {
        let url = cfg.url.trim().trim_end_matches('/').to_string();
        let configured = cfg.enabled && !url.is_empty();
        if !configured {
            return AceStepStatus {
                configured: false,
                available: false,
                busy: self.is_busy(),
                url,
                auto_fill: cfg.auto_fill,
                engine: String::new(),
                mock: None,
                worker_configured: None,
                error: None,
            };
        }
        let client = match AceStepClient::new(&url, Duration::from_millis(cfg.timeout_ms.max(5_000)))
        {
            Ok(c) => c,
            Err(e) => {
                return AceStepStatus {
                    configured: true,
                    available: false,
                    busy: self.is_busy(),
                    url,
                    auto_fill: cfg.auto_fill,
                    engine: String::new(),
                    mock: None,
                    worker_configured: None,
                    error: Some(e),
                };
            }
        };
        match client.health().await {
            Ok(data) => AceStepStatus {
                configured: true,
                available: data.get("ok").and_then(|v| v.as_bool()).unwrap_or(false),
                busy: self.is_busy()
                    || data.get("busy").and_then(|v| v.as_bool()).unwrap_or(false),
                url,
                auto_fill: cfg.auto_fill,
                engine: data
                    .get("engine")
                    .and_then(|v| v.as_str())
                    .unwrap_or("ace-step")
                    .to_string(),
                mock: data.get("mock").and_then(|v| v.as_bool()),
                worker_configured: data.get("workerConfigured").and_then(|v| v.as_bool()),
                error: None,
            },
            Err(e) => AceStepStatus {
                configured: true,
                available: false,
                busy: self.is_busy(),
                url,
                auto_fill: cfg.auto_fill,
                engine: String::new(),
                mock: None,
                worker_configured: None,
                error: Some(e),
            },
        }
    }

    /// Generate a track via ACE-Step, persist it into the local music library,
    /// refresh the index, and enqueue it on `station` (starting playback if idle).
    pub async fn generate_and_queue(
        &self,
        cfg: &AceStepSettings,
        station: &MusicStation,
        raw_args: &str,
        invoker: &str,
    ) -> Result<GeneratedTrack, String> {
        if !cfg.enabled || cfg.url.trim().is_empty() {
            return Err(
                "Music generation is off — enable ACE-Step and set aceStepUrl in Settings.".into(),
            );
        }
        let (prompt, duration_sec) = parse_generate_args(raw_args);
        if prompt.is_empty() {
            return Err(
                "Usage: !generate <prompt> [--dur <seconds>] (ACE-Step music generation)".into(),
            );
        }
        if prompt.chars().count() > 500 {
            return Err("Generation failed: prompt too long (max 500 chars).".into());
        }
        // Per-invoker rate limit (30s)
        {
            let now = Instant::now();
            let mut map = self.cooldowns.lock().unwrap_or_else(|e| e.into_inner());
            map.retain(|_, t| now.saturating_duration_since(*t) < Duration::from_secs(USER_COOLDOWN_SECS));
            if let Some(prev) = map.get(invoker) {
                let left = USER_COOLDOWN_SECS.saturating_sub(now.saturating_duration_since(*prev).as_secs());
                if left > 0 {
                    return Err(format!(
                        "Rate limit: wait {left}s before generating another ACE-Step track."
                    ));
                }
            }
        }
        if self.busy.swap(true, Ordering::SeqCst) {
            return Err("ACE-Step generation is already running — wait for it to finish.".into());
        }
        let _guard = BusyReset(&self.busy);

        let client = AceStepClient::new(
            &cfg.url,
            Duration::from_millis(cfg.timeout_ms.clamp(10_000, 900_000)),
        )?;
        let submitted = client
            .submit(&prompt, duration_sec, None, None, None)
            .await
            .map_err(|e| format!("Generation failed: {e}"))?;
        let done = client
            .wait_for_job(&submitted.id)
            .await
            .map_err(|e| format!("Generation failed: {e}"))?;

        let music_dir = station.local.music_dir();
        let target_path = resolve_or_download_audio(
            &client,
            music_dir,
            &cfg.output_dir,
            cfg.max_files,
            &done,
            &prompt,
        )
        .await
        .map_err(|e| format!("Generation failed: {e}"))?;

        {
            let mut map = self.cooldowns.lock().unwrap_or_else(|e| e.into_inner());
            map.insert(invoker.to_string(), Instant::now());
        }

        station.local.refresh();
        let track = find_track_by_path(station, &target_path);
        let title = track
            .as_ref()
            .map(|t| t.title.clone())
            .unwrap_or_else(|| prompt_slug(&prompt));
        let track_id = track.as_ref().map(|t| t.id.clone());

        if let Some(t) = track {
            let queued = QueuedSong::from_track(t, QueueSource::User);
            let idle = station.player.get_state() == crate::player::PlayerState::Idle;
            {
                let mut q = station.queue.lock().expect("queue");
                q.add(queued.clone());
            }
            if idle {
                let _ = station.play_next_async().await;
            }
        }

        Ok(GeneratedTrack {
            job_id: done.id,
            path: target_path,
            track_id,
            title,
        })
    }
}

struct BusyReset<'a>(&'a AtomicBool);
impl Drop for BusyReset<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::SeqCst);
    }
}

async fn resolve_or_download_audio(
    client: &AceStepClient,
    music_dir: &Path,
    output_dir_rel: &str,
    max_files: usize,
    job: &AceStepJob,
    prompt: &str,
) -> Result<PathBuf, String> {
    let out_dir = safe_output_dir(music_dir, output_dir_rel)?;
    std::fs::create_dir_all(&out_dir).map_err(|e| format!("mkdir output dir: {e}"))?;
    let canon_music = music_dir
        .canonicalize()
        .map_err(|e| format!("music dir canonicalize: {e}"))?;

    // Shared-volume fast path: sidecar already wrote into music_dir.
    if let Some(rel) = job.path.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        let candidate = music_dir.join(rel);
        if candidate.is_file()
            && let Ok(canon) = candidate.canonicalize()
            && canon.starts_with(&canon_music)
        {
            prune_old_files(&out_dir, max_files);
            return Ok(canon);
        }
    }

    // HTTP audio download path (remote sidecar or separate filesystem).
    let audio = client.download_audio(&job.id).await?;
    let ext = sniff_audio_ext(&audio);
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let short_id: String = job.id.chars().filter(|c| c.is_ascii_alphanumeric()).take(8).collect();
    let slug = prompt_slug(prompt);
    let fname = format!("{ts}-{slug}-{short_id}{ext}");
    let dest = out_dir.join(fname);
    std::fs::write(&dest, &audio).map_err(|e| format!("write generated audio: {e}"))?;
    prune_old_files(&out_dir, max_files);
    dest.canonicalize()
        .map_err(|e| format!("canonicalize output: {e}"))
}

fn find_track_by_path(station: &MusicStation, canon: &Path) -> Option<crate::track::Track> {
    let all = station.local.search("", 100_000);
    for t in all {
        if let Some(p) = station.local.path_for_id(&t.id)
            && p.canonicalize().ok().as_deref() == Some(canon)
        {
            return Some(t);
        }
    }
    None
}

pub fn validate_base_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return Err("ACE-Step URL is empty".into());
    }
    let parsed = reqwest::Url::parse(trimmed).map_err(|_| "ACE-Step URL is invalid".to_string())?;
    match parsed.scheme() {
        "http" | "https" => {}
        s => return Err(format!("ACE-Step URL must be http or https (got {s})")),
    }
    if parsed.host_str().is_none() {
        return Err("ACE-Step URL missing host".into());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("ACE-Step URL must not embed credentials".into());
    }
    Ok(trimmed.to_string())
}

fn is_safe_job_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn parse_job(v: &Value) -> Result<AceStepJob, String> {
    let id = v
        .get("id")
        .or_else(|| v.get("job_id"))
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if id.is_empty() {
        return Err("ACE-Step response missing job id".into());
    }
    let status = v
        .get("status")
        .and_then(|x| x.as_str())
        .unwrap_or("error")
        .trim()
        .to_ascii_lowercase();
    let path = v
        .get("path")
        .and_then(|x| x.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let error = v
        .get("error")
        .and_then(|x| x.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    Ok(AceStepJob {
        id,
        status,
        path,
        error,
    })
}

pub fn safe_output_dir(music_dir: &Path, rel: &str) -> Result<PathBuf, String> {
    let clean = rel.trim().replace('\\', "/");
    let chosen = if clean.is_empty() {
        "generated/ace-step"
    } else {
        clean.as_str()
    };
    let p = Path::new(chosen);
    if p.is_absolute() {
        return Err("aceStepOutputDir must be relative to MUSIC_DIR".into());
    }
    let mut joined = music_dir.to_path_buf();
    for c in p.components() {
        match c {
            Component::Normal(seg) => joined.push(seg),
            Component::CurDir => {}
            _ => return Err("aceStepOutputDir escapes MUSIC_DIR".into()),
        }
    }
    Ok(joined)
}

pub fn sniff_audio_ext(data: &[u8]) -> &'static str {
    if data.len() >= 12 && &data[0..4] == b"RIFF" && &data[8..12] == b"WAVE" {
        ".wav"
    } else if data.len() >= 4 && &data[0..4] == b"fLaC" {
        ".flac"
    } else if data.len() >= 4 && &data[0..4] == b"OggS" {
        ".ogg"
    } else {
        ".mp3"
    }
}

pub fn prompt_slug(prompt: &str) -> String {
    let mut out = String::new();
    let mut dash = false;
    for c in prompt.to_ascii_lowercase().chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c);
            dash = false;
        } else if !dash && !out.is_empty() {
            out.push('-');
            dash = true;
        }
        if out.len() >= 36 {
            break;
        }
    }
    let trimmed = out.trim_matches('-');
    if trimmed.is_empty() {
        "track".into()
    } else {
        trimmed.to_string()
    }
}

/// Parse `!generate <prompt> [--dur <sec>]` into `(prompt, duration_sec)`.
pub fn parse_generate_args(raw: &str) -> (String, u32) {
    let tokens: Vec<&str> = raw.split_whitespace().collect();
    let mut prompt_parts = Vec::new();
    let mut dur: u32 = 120;
    let mut i = 0;
    while i < tokens.len() {
        let tok = tokens[i];
        if (tok == "--dur" || tok == "--duration" || tok == "-d")
            && let Some(next) = tokens.get(i + 1)
            && let Ok(n) = next.parse::<u32>()
        {
            dur = n.clamp(5, 600);
            i += 2;
            continue;
        }
        prompt_parts.push(tok);
        i += 1;
    }
    (prompt_parts.join(" "), dur)
}

pub fn prune_old_files(dir: &Path, max_files: usize) {
    if max_files == 0 {
        return;
    }
    let Ok(rd) = std::fs::read_dir(dir) else {
        return;
    };
    let mut files: Vec<(SystemTime, PathBuf)> = rd
        .flatten()
        .filter_map(|entry| {
            let path = entry.path();
            if !path.is_file() {
                return None;
            }
            let mtime = entry
                .metadata()
                .ok()
                .and_then(|m| m.modified().ok())
                .unwrap_or(UNIX_EPOCH);
            Some((mtime, path))
        })
        .collect();
    if files.len() <= max_files {
        return;
    }
    files.sort_by_key(|(t, _)| *t);
    let drop_n = files.len() - max_files;
    for (_, path) in files.into_iter().take(drop_n) {
        let _ = std::fs::remove_file(path);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_prompt_and_duration_flag() {
        assert_eq!(
            parse_generate_args("ambient space synth --dur 45"),
            ("ambient space synth".into(), 45)
        );
        assert_eq!(parse_generate_args("--duration 9999 epic"), ("epic".into(), 600));
        assert_eq!(parse_generate_args("chill beats"), ("chill beats".into(), 120));
    }

    #[test]
    fn validates_output_dir_containment() {
        let root = Path::new("/music");
        assert!(safe_output_dir(root, "generated/ace-step").is_ok());
        assert!(safe_output_dir(root, "../escape").is_err());
        assert!(safe_output_dir(root, "/etc/passwd").is_err());
    }

    #[test]
    fn sniffs_audio_extensions() {
        assert_eq!(sniff_audio_ext(b"RIFF\x00\x00\x00\x00WAVEfmt "), ".wav");
        assert_eq!(sniff_audio_ext(b"fLaC\x00\x00"), ".flac");
        assert_eq!(sniff_audio_ext(b"OggS\x00\x00"), ".ogg");
        assert_eq!(sniff_audio_ext(b"\xff\xfb\x90\x00"), ".mp3");
    }

    #[test]
    fn rejects_invalid_base_urls() {
        assert!(validate_base_url("http://127.0.0.1:7865").is_ok());
        assert!(validate_base_url("file:///etc/passwd").is_err());
        assert!(validate_base_url("http://user:pass@localhost:7865").is_err());
    }

    #[test]
    fn prunes_oldest_files_above_cap() {
        let dir = std::env::temp_dir().join(format!(
            "mp-acestep-prune-{}",
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        for i in 0..5 {
            std::fs::write(dir.join(format!("f{i}.mp3")), b"x").unwrap();
            std::thread::sleep(Duration::from_millis(10));
        }
        prune_old_files(&dir, 2);
        let remaining: usize = std::fs::read_dir(&dir).unwrap().count();
        assert_eq!(remaining, 2);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
