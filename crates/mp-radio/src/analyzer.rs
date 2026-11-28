// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! OQ2 — Local audio analyzer (`keyfinder-cli` for musical key + `aubio tempo` for BPM).
//! Fail-open: returns `None` when CLI tools are absent on PATH.

use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnalyzedTrack {
    pub musical_key: Option<String>,
    pub key_scale: Option<String>,
    pub bpm: Option<i64>,
}

impl AnalyzedTrack {
    pub fn is_empty(&self) -> bool {
        self.musical_key.is_none() && self.bpm.is_none()
    }
}

fn tool_on_path(bin: &str, arg: &str) -> bool {
    Command::new(bin)
        .arg(arg)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok()
}

pub fn keyfinder_available() -> bool {
    tool_on_path("keyfinder-cli", "--help")
}

pub fn aubio_available() -> bool {
    tool_on_path("aubio", "--help")
}

pub fn analyzer_available() -> bool {
    keyfinder_available() || aubio_available()
}

/// Parse `keyfinder-cli` stdout (e.g. `"Am"`, `"F#m"`, `"Bb"`, `"C major"`, `"8A"`).
pub fn parse_keyfinder_output(raw: &str) -> Option<(String, String)> {
    let line = raw
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())?;
    if line.len() > 24 {
        return None;
    }
    let mut parts = line.split_whitespace();
    let first = parts.next()?;
    let second = parts.next().map(str::to_ascii_lowercase);
    let mut chars = first.chars();
    let letter = chars.next()?;
    if !matches!(letter, 'A'..='G' | 'a'..='g') {
        return None;
    }
    let rest: String = chars.collect();
    let (acc, tail) = if let Some(r) = rest.strip_prefix('#').or_else(|| rest.strip_prefix('♯')) {
        ("#", r)
    } else if let Some(r) = rest.strip_prefix('b').or_else(|| rest.strip_prefix('♭')) {
        ("b", r)
    } else {
        ("", rest.as_str())
    };
    let root = format!("{}{acc}", letter.to_ascii_uppercase());
    let tail_l = tail.to_ascii_lowercase();
    let is_minor = tail_l == "m"
        || tail_l == "min"
        || tail_l == "minor"
        || second
            .as_deref()
            .is_some_and(|s| s == "m" || s == "min" || s == "minor");
    let scale = if is_minor { "minor" } else { "major" };
    Some((root, scale.to_string()))
}

/// Parse `aubio tempo` stdout into a rounded BPM clamped to 40..=260.
pub fn parse_aubio_bpm(raw: &str) -> Option<i64> {
    // `aubio tempo` outputs beat timestamps or `123.45 bpm`; handle both.
    let mut beat_times: Vec<f64> = Vec::new();
    for line in raw.lines() {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        if let Some(before) = t.to_ascii_lowercase().strip_suffix("bpm")
            && let Ok(v) = before.trim().parse::<f64>()
            && v.is_finite()
            && (40.0..=260.0).contains(&v)
        {
            return Some(v.round() as i64);
        }
        if let Ok(sec) = t.parse::<f64>()
            && sec.is_finite()
            && sec >= 0.0
        {
            beat_times.push(sec);
        }
    }
    if beat_times.len() < 4 {
        return None;
    }
    let mut intervals: Vec<f64> = beat_times
        .windows(2)
        .map(|w| w[1] - w[0])
        .filter(|d| *d > 0.15 && *d < 2.0)
        .collect();
    if intervals.is_empty() {
        return None;
    }
    intervals.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let median = intervals[intervals.len() / 2];
    let bpm = (60.0 / median).round() as i64;
    if (40..=260).contains(&bpm) {
        Some(bpm)
    } else {
        None
    }
}

fn run_with_timeout(mut cmd: Command, timeout: Duration) -> Option<String> {
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                let out = child.wait_with_output().ok()?;
                return Some(String::from_utf8_lossy(&out.stdout).to_string());
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}

/// Analyze a single local audio file using `keyfinder-cli` and `aubio tempo`.
/// Blocking; call from `tokio::task::spawn_blocking`.
pub fn analyze_audio_file(path: &Path) -> Option<AnalyzedTrack> {
    if !path.is_file() {
        return None;
    }
    let timeout = Duration::from_secs(30);
    let key_pair = if keyfinder_available() {
        let mut cmd = Command::new("keyfinder-cli");
        cmd.arg(path);
        run_with_timeout(cmd, timeout).and_then(|out| parse_keyfinder_output(&out))
    } else {
        None
    };
    let bpm = if aubio_available() {
        let mut cmd = Command::new("aubio");
        cmd.arg("tempo").arg(path);
        run_with_timeout(cmd, timeout).and_then(|out| parse_aubio_bpm(&out))
    } else {
        None
    };
    let res = AnalyzedTrack {
        musical_key: key_pair.as_ref().map(|(k, _)| k.clone()),
        key_scale: key_pair.map(|(_, s)| s),
        bpm,
    };
    if res.is_empty() { None } else { Some(res) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_keyfinder_outputs() {
        assert_eq!(
            parse_keyfinder_output("Am\n"),
            Some(("A".into(), "minor".into()))
        );
        assert_eq!(
            parse_keyfinder_output("F#m"),
            Some(("F#".into(), "minor".into()))
        );
        assert_eq!(
            parse_keyfinder_output("Bb major"),
            Some(("Bb".into(), "major".into()))
        );
        assert_eq!(
            parse_keyfinder_output("C"),
            Some(("C".into(), "major".into()))
        );
        assert_eq!(parse_keyfinder_output("not a key"), None);
    }

    #[test]
    fn parses_aubio_bpm_direct_and_timestamps() {
        assert_eq!(parse_aubio_bpm("128.4 bpm\n"), Some(128));
        // 0.5s beat spacing => 120 BPM
        let beats = "0.500\n1.000\n1.500\n2.000\n2.500\n";
        assert_eq!(parse_aubio_bpm(beats), Some(120));
        assert_eq!(parse_aubio_bpm("0.5\n1.0\n"), None);
    }
}
