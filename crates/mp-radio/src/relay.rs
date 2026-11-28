// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! R-R6 — External relay scheduler (timer-driven bumpers while relaying a live profile URL).

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, RwLock};
use std::time::Duration;

use mp_config::RadioConfig;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RelaySpec {
    pub profile: String,
    pub url: String,
    pub interval_sec: u64,
}

#[derive(Debug, Clone, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RelayStatus {
    pub active: bool,
    pub profile: Option<String>,
    pub url: Option<String>,
    pub interval_sec: u64,
}

/// Extract active relay specification from the current radio profile, if configured.
pub fn resolve_relay_from_profile(cfg: &RadioConfig) -> Option<RelaySpec> {
    if !cfg.enabled {
        return None;
    }
    let profile = cfg.profiles.get(&cfg.active_profile)?;
    let url = profile
        .music
        .relay_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())?;
    let lower = url.to_ascii_lowercase();
    if !(lower.starts_with("http://") || lower.starts_with("https://")) {
        return None;
    }
    let interval_sec = profile.music.relay_bumper_interval_sec.clamp(30, 3600);
    Some(RelaySpec {
        profile: cfg.active_profile.clone(),
        url: url.to_string(),
        interval_sec,
    })
}

pub struct RelayScheduler {
    generation: Arc<AtomicU64>,
    current: RwLock<Option<RelaySpec>>,
}

impl Default for RelayScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl RelayScheduler {
    pub fn new() -> Self {
        Self {
            generation: Arc::new(AtomicU64::new(0)),
            current: RwLock::new(None),
        }
    }

    pub fn stop(&self) {
        self.generation.fetch_add(1, Ordering::SeqCst);
        *self.current.write().unwrap_or_else(|e| e.into_inner()) = None;
    }

    /// Reconcile the relay timer with `cfg`. If the active profile defines a `relay_url`,
    /// spawns a generation-guarded interval task that calls `on_tick` every `interval_sec`.
    pub fn sync<F, Fut>(&self, cfg: &RadioConfig, on_tick: F) -> Option<RelaySpec>
    where
        F: Fn() -> Fut + Send + Sync + 'static,
        Fut: std::future::Future<Output = ()> + Send + 'static,
    {
        let next = resolve_relay_from_profile(cfg);
        {
            let cur = self.current.read().unwrap_or_else(|e| e.into_inner());
            if *cur == next {
                return next;
            }
        }
        let generation = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        *self.current.write().unwrap_or_else(|e| e.into_inner()) = next.clone();
        if let Some(spec) = next.clone()
            && let Ok(handle) = tokio::runtime::Handle::try_current()
        {
            let gen_slot = Arc::clone(&self.generation);
            let interval = Duration::from_secs(spec.interval_sec);
            handle.spawn(async move {
                loop {
                    tokio::time::sleep(interval).await;
                    if gen_slot.load(Ordering::SeqCst) != generation {
                        break;
                    }
                    on_tick().await;
                }
            });
        }
        next
    }

    pub fn status(&self) -> RelayStatus {
        let cur = self
            .current
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        match cur {
            Some(s) => RelayStatus {
                active: true,
                profile: Some(s.profile),
                url: Some(s.url),
                interval_sec: s.interval_sec,
            },
            None => RelayStatus {
                active: false,
                profile: None,
                url: None,
                interval_sec: 0,
            },
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_relay_only_when_enabled_and_http_url() {
        let mut cfg = RadioConfig::default();
        assert!(resolve_relay_from_profile(&cfg).is_none());
        cfg.enabled = true;
        cfg.profiles
            .get_mut("lobby")
            .unwrap()
            .music
            .relay_url = Some("https://radio.example.com/stream.mp3".into());
        cfg.profiles
            .get_mut("lobby")
            .unwrap()
            .music
            .relay_bumper_interval_sec = 10; // clamps to 30
        let spec = resolve_relay_from_profile(&cfg).unwrap();
        assert_eq!(spec.url, "https://radio.example.com/stream.mp3");
        assert_eq!(spec.interval_sec, 30);

        cfg.profiles
            .get_mut("lobby")
            .unwrap()
            .music
            .relay_url = Some("file:///etc/passwd".into());
        assert!(resolve_relay_from_profile(&cfg).is_none());
    }

    #[tokio::test]
    async fn stop_invalidates_generation() {
        let sched = RelayScheduler::new();
        let mut cfg = RadioConfig {
            enabled: true,
            ..Default::default()
        };
        cfg.profiles
            .get_mut("lobby")
            .unwrap()
            .music
            .relay_url = Some("https://stream.example.org/live".into());
        let spec = sched.sync(&cfg, || async {});
        assert!(spec.is_some());
        assert!(sched.status().active);
        sched.stop();
        assert!(!sched.status().active);
    }
}
