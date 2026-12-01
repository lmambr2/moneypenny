// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Fail-open deterministic emergency transport fallback.
//!
//! When `moneypenny-app` is restarting or temporarily disconnected from the IPC
//! socket, `moneypenny-media` still honors basic `!stop`, `!pause`, `!resume`,
//! and `!vol <0-100>` directly so nobody is ever stuck with un-stoppable audio.

use crate::player::MediaEngine;

pub fn try_handle_fallback(body: &str, engine: &MediaEngine) -> Option<String> {
    let trimmed = body.trim();
    let mut parts = trimmed.split_whitespace();
    let cmd = parts.next()?.to_ascii_lowercase();
    match cmd.as_str() {
        "!stop" => {
            engine.stop();
            engine.flush_voice();
            Some("Playback stopped (media fallback: app reconnecting).".into())
        }
        "!pause" => {
            if engine.pause() {
                Some("Playback paused (media fallback).".into())
            } else {
                Some("Nothing is currently playing.".into())
            }
        }
        "!resume" | "!unpause" => {
            if engine.resume() {
                Some("Playback resumed (media fallback).".into())
            } else {
                Some("Nothing is currently paused.".into())
            }
        }
        "!vol" | "!volume" => {
            let arg = parts.next()?;
            let pct: f64 = arg.parse().ok()?;
            if !(0.0..=100.0).contains(&pct) {
                return Some("Volume must be between 0 and 100.".into());
            }
            engine.set_volume(pct);
            Some(format!("Volume set to {}% (media fallback).", pct as u32))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::mixer::MixerConfig;

    #[test]
    fn fallback_handles_stop_and_volume_only() {
        let (engine, _rx) = MediaEngine::new(vec![], MixerConfig::default());
        assert!(try_handle_fallback("!stop", &engine).is_some());
        assert!(try_handle_fallback("!vol 35", &engine).unwrap().contains("35%"));
        assert!((engine.snapshot().volume - 35.0).abs() < 0.01);
        assert!(try_handle_fallback("!ask hello", &engine).is_none());
    }
}
