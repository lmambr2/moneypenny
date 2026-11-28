// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Lyrics provider: local `.lrc` sidecar + LRCLIB HTTP API with TTL cache.
//! Matches `bot/web/src/views/Lyrics.vue`: `{ lyrics: [{ time, text, translation? }] }`.

use std::collections::HashMap;
use std::path::Path;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

const DEFAULT_LRCLIB_URL: &str = "https://lrclib.net";
const MAX_LRC_BYTES: usize = 512 * 1024;
const CACHE_TTL: Duration = Duration::from_secs(15 * 60);
const CACHE_MAX: usize = 256;
const UA: &str = "Moneypenny-MusicBot/1.0 (+https://github.com/lmambr2/moneypenny)";

#[derive(Debug, Clone, PartialEq)]
pub struct LyricLine {
    pub time: f64,
    pub text: String,
    pub translation: Option<String>,
}

impl LyricLine {
    pub fn to_json(&self) -> Value {
        let mut obj = json!({
            "time": self.time,
            "text": self.text,
        });
        if let Some(tr) = &self.translation {
            obj["translation"] = json!(tr);
        }
        obj
    }
}

/// Parse standard synced LRC (`[mm:ss.xx]` or `[mm:ss.xxx]`).
/// Supports multiple timestamps per line and bilingual duplicate timestamps.
pub fn parse_lrc(raw: &str) -> Vec<LyricLine> {
    let mut entries: Vec<(f64, String)> = Vec::new();
    for line in raw.lines() {
        let mut rest = line.trim();
        if rest.is_empty() {
            continue;
        }
        let mut stamps = Vec::new();
        while rest.starts_with('[') {
            let Some(close) = rest.find(']') else {
                break;
            };
            let tag = &rest[1..close];
            if let Some(t) = parse_lrc_timestamp(tag) {
                stamps.push(t);
                rest = &rest[close + 1..];
            } else {
                // Metadata tag like [ar:Artist] or [ti:Title]
                rest = &rest[close + 1..];
                if stamps.is_empty() {
                    rest = "";
                    break;
                }
            }
        }
        let text = rest.trim();
        if stamps.is_empty() || text.is_empty() {
            continue;
        }
        for t in stamps {
            entries.push((t, text.to_string()));
        }
    }
    entries.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
    let mut out: Vec<LyricLine> = Vec::with_capacity(entries.len());
    for (time, text) in entries {
        if let Some(last) = out.last_mut()
            && (last.time - time).abs() < 0.005
            && last.translation.is_none()
            && last.text != text
        {
            last.translation = Some(text);
            continue;
        }
        out.push(LyricLine {
            time,
            text,
            translation: None,
        });
    }
    out
}

fn parse_lrc_timestamp(tag: &str) -> Option<f64> {
    let (min_s, sec_s) = tag.split_once(':')?;
    if min_s.is_empty() || !min_s.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let mins: f64 = min_s.parse().ok()?;
    let secs: f64 = sec_s.parse().ok()?;
    if !secs.is_finite() || secs < 0.0 || secs >= 60.0 {
        return None;
    }
    Some(((mins * 60.0 + secs) * 1000.0).round() / 1000.0)
}

/// Convert plain unsynced lyrics into LyricLine rows (`time = 0.0`).
pub fn parse_plain_lyrics(raw: &str) -> Vec<LyricLine> {
    raw.lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .map(|l| LyricLine {
            time: 0.0,
            text: l.to_string(),
            translation: None,
        })
        .collect()
}

/// Read a sibling `.lrc` file next to a local audio file if present.
pub fn read_local_lrc(audio_path: &Path) -> Option<Vec<LyricLine>> {
    let lrc_path = audio_path.with_extension("lrc");
    let meta = std::fs::metadata(&lrc_path).ok()?;
    if !meta.is_file() || meta.len() as usize > MAX_LRC_BYTES {
        return None;
    }
    let text = std::fs::read_to_string(&lrc_path).ok()?;
    let synced = parse_lrc(&text);
    if !synced.is_empty() {
        Some(synced)
    } else {
        let plain = parse_plain_lyrics(&text);
        (!plain.is_empty()).then_some(plain)
    }
}

struct CacheEntry {
    at: Instant,
    lines: Vec<LyricLine>,
}

pub struct LyricsProvider {
    base_url: String,
    http: reqwest::Client,
    cache: Mutex<HashMap<String, CacheEntry>>,
}

impl Default for LyricsProvider {
    fn default() -> Self {
        Self::from_env()
    }
}

impl LyricsProvider {
    pub fn from_env() -> Self {
        let base_url = std::env::var("LRCLIB_URL")
            .ok()
            .map(|s| s.trim().trim_end_matches('/').to_string())
            .unwrap_or_else(|| DEFAULT_LRCLIB_URL.to_string());
        Self::with_base_url(base_url)
    }

    pub fn with_base_url(base_url: impl Into<String>) -> Self {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(6))
            .user_agent(UA)
            .build()
            .expect("reqwest");
        Self {
            base_url: base_url.into().trim().trim_end_matches('/').to_string(),
            http,
            cache: Mutex::new(HashMap::new()),
        }
    }

    pub async fn fetch(
        &self,
        title: &str,
        artist: &str,
        album: &str,
        duration_sec: Option<u32>,
        local_path: Option<&Path>,
    ) -> Vec<LyricLine> {
        if let Some(p) = local_path
            && let Some(local) = read_local_lrc(p)
        {
            return local;
        }
        let (clean_artist, clean_title) = split_artist_title(artist, title);
        if clean_title.is_empty() {
            return Vec::new();
        }
        let cache_key = format!(
            "{}::{}",
            clean_artist.to_ascii_lowercase(),
            clean_title.to_ascii_lowercase()
        );
        {
            let g = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(hit) = g.get(&cache_key)
                && hit.at.elapsed() < CACHE_TTL
            {
                return hit.lines.clone();
            }
        }
        if self.base_url.is_empty() {
            return Vec::new();
        }

        let mut lines = self
            .query_lrclib_get(&clean_title, &clean_artist, album, duration_sec)
            .await;
        if lines.is_empty() {
            lines = self.query_lrclib_search(&clean_title, &clean_artist).await;
        }

        {
            let mut g = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if g.len() >= CACHE_MAX {
                g.retain(|_, v| v.at.elapsed() < CACHE_TTL);
                if g.len() >= CACHE_MAX {
                    g.clear();
                }
            }
            g.insert(
                cache_key,
                CacheEntry {
                    at: Instant::now(),
                    lines: lines.clone(),
                },
            );
        }
        lines
    }

    async fn query_lrclib_get(
        &self,
        title: &str,
        artist: &str,
        album: &str,
        duration_sec: Option<u32>,
    ) -> Vec<LyricLine> {
        if artist.is_empty() {
            return Vec::new();
        }
        let mut params: Vec<(&str, String)> = vec![
            ("track_name", title.to_string()),
            ("artist_name", artist.to_string()),
        ];
        if !album.trim().is_empty() && !album.eq_ignore_ascii_case("unknown") {
            params.push(("album_name", album.trim().to_string()));
        }
        if let Some(d) = duration_sec.filter(|n| *n > 0) {
            params.push(("duration", d.to_string()));
        }
        let url = format!("{}/api/get", self.base_url);
        let Ok(res) = self.http.get(&url).query(&params).send().await else {
            return Vec::new();
        };
        if !res.status().is_success() {
            return Vec::new();
        }
        let Ok(v) = res.json::<Value>().await else {
            return Vec::new();
        };
        extract_lrclib_lines(&v)
    }

    async fn query_lrclib_search(&self, title: &str, artist: &str) -> Vec<LyricLine> {
        let q = if artist.is_empty() {
            title.to_string()
        } else {
            format!("{artist} {title}")
        };
        let url = format!("{}/api/search", self.base_url);
        let Ok(res) = self.http.get(&url).query(&[("q", q.as_str())]).send().await else {
            return Vec::new();
        };
        if !res.status().is_success() {
            return Vec::new();
        }
        let Ok(Value::Array(items)) = res.json::<Value>().await else {
            return Vec::new();
        };
        // Prefer an entry with syncedLyrics, then plainLyrics.
        for item in &items {
            if item
                .get("syncedLyrics")
                .and_then(|v| v.as_str())
                .is_some_and(|s| !s.trim().is_empty())
            {
                let lines = extract_lrclib_lines(item);
                if !lines.is_empty() {
                    return lines;
                }
            }
        }
        for item in &items {
            let lines = extract_lrclib_lines(item);
            if !lines.is_empty() {
                return lines;
            }
        }
        Vec::new()
    }
}

fn extract_lrclib_lines(v: &Value) -> Vec<LyricLine> {
    if let Some(synced) = v.get("syncedLyrics").and_then(|x| x.as_str()) {
        let lines = parse_lrc(synced);
        if !lines.is_empty() {
            return lines;
        }
    }
    if let Some(plain) = v.get("plainLyrics").and_then(|x| x.as_str()) {
        return parse_plain_lyrics(plain);
    }
    Vec::new()
}

fn split_artist_title(artist: &str, title: &str) -> (String, String) {
    let a = artist.trim();
    let t = title.trim();
    if (!a.is_empty() && !a.eq_ignore_ascii_case("unknown") && !a.eq_ignore_ascii_case("unknown artist"))
        || !t.contains(" - ")
    {
        let clean_a = if a.eq_ignore_ascii_case("unknown") || a.eq_ignore_ascii_case("unknown artist") {
            String::new()
        } else {
            a.to_string()
        };
        return (clean_a, strip_video_noise(t));
    }
    if let Some((left, right)) = t.split_once(" - ") {
        return (left.trim().to_string(), strip_video_noise(right));
    }
    (String::new(), strip_video_noise(t))
}

fn strip_video_noise(title: &str) -> String {
    let mut s = title.trim().to_string();
    for suffix in [
        "(Official Video)",
        "(Official Music Video)",
        "(Official Audio)",
        "(Lyrics)",
        "(Lyric Video)",
        "[Official Video]",
        "[Official Audio]",
        "[Lyrics]",
    ] {
        if let Some(idx) = s.to_ascii_lowercase().find(&suffix.to_ascii_lowercase()) {
            s.truncate(idx);
            s = s.trim().to_string();
        }
    }
    s
}

/// Format lyrics into a chat-friendly snippet bounded by `max_chars`.
pub fn format_lyrics_for_chat(title: &str, lines: &[LyricLine], max_chars: usize) -> String {
    if lines.is_empty() {
        return format!("No lyrics available for {title}.");
    }
    let mut out = format!("🎵 Lyrics — {title}\n");
    for line in lines {
        let next = format!("{}\n", line.text);
        if out.chars().count() + next.chars().count() + 12 > max_chars {
            out.push_str("… (more in web Lyrics view)");
            break;
        }
        out.push_str(&next);
    }
    out.trim_end().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_synced_and_bilingual_lrc() {
        let raw = "\
[ti:Starlight]
[ar:Muse]
[00:10.50][01:00.25]Far away
[00:10.50]Loin d'ici
[00:15.00]This ship is taking me far away
";
        let lines = parse_lrc(raw);
        assert_eq!(lines.len(), 3);
        assert!((lines[0].time - 10.5).abs() < 0.01);
        assert_eq!(lines[0].text, "Far away");
        assert_eq!(lines[0].translation.as_deref(), Some("Loin d'ici"));
        assert!((lines[1].time - 15.0).abs() < 0.01);
        assert!((lines[2].time - 60.25).abs() < 0.01);
    }

    #[test]
    fn reads_local_lrc_sidecar() {
        let dir = std::env::temp_dir().join(format!(
            "mp-lyrics-test-{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let mp3 = dir.join("track.mp3");
        let lrc = dir.join("track.lrc");
        std::fs::write(&mp3, b"fake").unwrap();
        std::fs::write(&lrc, "[00:01.00]Line one\n[00:05.50]Line two\n").unwrap();
        let got = read_local_lrc(&mp3).unwrap();
        assert_eq!(got.len(), 2);
        assert_eq!(got[0].text, "Line one");
        assert_eq!(got[1].time, 5.5);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn splits_artist_from_title_and_strips_video_noise() {
        let (a, t) = split_artist_title("Unknown", "Daft Punk - Instant Crush (Official Video)");
        assert_eq!(a, "Daft Punk");
        assert_eq!(t, "Instant Crush");
    }

    #[test]
    fn formats_chat_lyrics_with_cap() {
        let lines = vec![
            LyricLine {
                time: 1.0,
                text: "First line".into(),
                translation: None,
            },
            LyricLine {
                time: 2.0,
                text: "Second line".into(),
                translation: None,
            },
        ];
        let s = format_lyrics_for_chat("Song", &lines, 400);
        assert!(s.contains("First line"));
        assert!(s.contains("Second line"));
        let short = format_lyrics_for_chat("Song", &lines, 35);
        assert!(short.contains("web Lyrics view"));
    }
}
