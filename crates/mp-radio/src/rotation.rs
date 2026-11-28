// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Artist/album separation for `!selecttracks`. Port of `orderKeysWithSeparation`.

#[derive(Debug, Clone)]
pub struct RotationMeta {
    pub artist: String,
    pub album: String,
}

#[derive(Debug, Clone, Copy)]
pub struct SeparationPolicy {
    pub enabled: bool,
    pub artist_window: usize,
    pub album_window: usize,
    pub relax_on_empty: bool,
}

impl Default for SeparationPolicy {
    fn default() -> Self {
        Self {
            enabled: true,
            artist_window: 4,
            album_window: 6,
            relax_on_empty: true,
        }
    }
}

pub fn order_keys_with_separation(
    keys: &[String],
    meta_of: impl Fn(&str) -> Option<RotationMeta>,
    policy: SeparationPolicy,
) -> Vec<String> {
    if !policy.enabled || keys.len() <= 1 {
        return keys.to_vec();
    }
    let mut remaining = keys.to_vec();
    let mut out = Vec::new();
    while !remaining.is_empty() {
        let mut pick = None;
        for (i, key) in remaining.iter().enumerate() {
            if fits(key, &out, &meta_of, &policy) {
                pick = Some(i);
                break;
            }
        }
        let idx = if let Some(i) = pick {
            i
        } else if !policy.relax_on_empty {
            out.append(&mut remaining);
            break;
        } else {
            softest(&remaining, &out, &meta_of, &policy)
        };
        if idx >= remaining.len() {
            break;
        }
        out.push(remaining.remove(idx));
    }
    out
}

fn norm(s: &str) -> String {
    s.trim().to_lowercase()
}

fn fits(
    key: &str,
    placed: &[String],
    meta_of: &impl Fn(&str) -> Option<RotationMeta>,
    policy: &SeparationPolicy,
) -> bool {
    let Some(meta) = meta_of(key) else {
        return true;
    };
    let artist = norm(&meta.artist);
    let album = norm(&meta.album);
    if artist.is_empty() && album.is_empty() {
        return true;
    }
    let artist_win = policy.artist_window.min(placed.len());
    let album_win = policy.album_window.min(placed.len());
    if !artist.is_empty() {
        let start = placed.len().saturating_sub(artist_win);
        for prev in &placed[start..] {
            if norm(&meta_of(prev).map(|m| m.artist).unwrap_or_default()) == artist {
                return false;
            }
        }
    }
    if !album.is_empty() {
        let start = placed.len().saturating_sub(album_win);
        for prev in &placed[start..] {
            if norm(&meta_of(prev).map(|m| m.album).unwrap_or_default()) == album {
                return false;
            }
        }
    }
    true
}

fn softest(
    remaining: &[String],
    placed: &[String],
    meta_of: &impl Fn(&str) -> Option<RotationMeta>,
    policy: &SeparationPolicy,
) -> usize {
    let mut best = 0usize;
    let mut best_score = i64::MAX;
    for (i, key) in remaining.iter().enumerate() {
        let meta = meta_of(key);
        let artist = meta.as_ref().map(|m| norm(&m.artist)).unwrap_or_default();
        let album = meta.as_ref().map(|m| norm(&m.album)).unwrap_or_default();
        let mut score = 0i64;
        let window = policy.artist_window.max(policy.album_window);
        for d in 1..=window {
            let Some(prev) = placed.get(placed.len().saturating_sub(d)) else {
                break;
            };
            let pm = meta_of(prev);
            if !artist.is_empty() && pm.as_ref().is_some_and(|m| norm(&m.artist) == artist) {
                score += (policy.artist_window as i64) - d as i64 + 1;
            }
            if !album.is_empty() && pm.as_ref().is_some_and(|m| norm(&m.album) == album) {
                score += ((policy.album_window as i64) - d as i64 + 1) / 2;
            }
        }
        if score < best_score {
            best_score = score;
            best = i;
        }
    }
    best
}

#[derive(Debug, Clone, Default)]
pub struct SmartTrackMeta {
    pub artist: String,
    pub album: String,
    pub musical_key: Option<String>,
    pub key_scale: Option<String>,
    pub energy: Option<f64>,
    pub rating_avg: Option<f64>,
    pub rating_count: i64,
}

/// Soft energy continuity: greedy walk avoiding jumps larger than `max_jump`.
pub fn order_by_energy_continuity(
    keys: &[String],
    energy_of: impl Fn(&str) -> Option<f64>,
    max_jump: f64,
) -> Vec<String> {
    if keys.len() <= 2 || !max_jump.is_finite() || max_jump <= 0.0 {
        return keys.to_vec();
    }
    let mut remaining: Vec<(String, Option<f64>)> =
        keys.iter().map(|k| (k.clone(), energy_of(k))).collect();
    if remaining.iter().filter(|(_, e)| e.is_some()).count() <= 1 {
        return keys.to_vec();
    }
    let mut out = Vec::with_capacity(remaining.len());
    out.push(remaining.remove(0));
    while !remaining.is_empty() {
        let prev_e = out.last().and_then(|(_, e)| *e);
        let pick = if let Some(pe) = prev_e {
            // Prefer first track within max_jump; else closest energy.
            remaining
                .iter()
                .position(|(_, e)| e.is_none_or(|v| (v - pe).abs() <= max_jump))
                .unwrap_or_else(|| {
                    remaining
                        .iter()
                        .enumerate()
                        .min_by(|(_, (_, a)), (_, (_, b))| {
                            let da = a.map(|v| (v - pe).abs()).unwrap_or(f64::INFINITY);
                            let db = b.map(|v| (v - pe).abs()).unwrap_or(f64::INFINITY);
                            da.partial_cmp(&db).unwrap_or(std::cmp::Ordering::Equal)
                        })
                        .map(|(i, _)| i)
                        .unwrap_or(0)
                })
        } else {
            0
        };
        out.push(remaining.remove(pick));
    }
    out.into_iter().map(|(k, _)| k).collect()
}

/// Full Auto-DJ smart rotation pipeline:
/// 1. Gentle rating boost (smoothed Bayesian score, bounded by `max_ratio`)
/// 2. Artist/album separation (`SeparationPolicy`)
/// 3. Energy continuity (`max_jump`)
/// 4. Optional Camelot harmonic sequencing
pub fn order_smart_rotation(
    keys: &[String],
    meta_of: impl Fn(&str) -> Option<SmartTrackMeta>,
    cfg: &mp_config::RadioConfig,
    profile: &mp_config::RadioProfile,
) -> Vec<String> {
    if keys.len() <= 1 {
        return keys.to_vec();
    }
    let mut work = keys.to_vec();

    // Stage 1: gentle rating-weighted ordering (stable when unrated).
    if cfg.rating_weight.enabled {
        let exp = cfg.rating_weight.exponent.clamp(0.1, 3.0);
        let max_ratio = cfg.rating_weight.max_ratio.clamp(1.0, 10.0);
        let mut scored: Vec<(usize, f64, String)> = work
            .into_iter()
            .enumerate()
            .map(|(idx, k)| {
                let boost = meta_of(&k)
                    .and_then(|m| {
                        if m.rating_count <= 0 {
                            return None;
                        }
                        let avg = m.rating_avg?;
                        // Bayesian smooth toward 3.0 with prior weight 2.
                        let smooth = (avg * m.rating_count as f64 + 6.0)
                            / (m.rating_count as f64 + 2.0);
                        let raw = (smooth / 3.0).powf(exp);
                        Some(raw.clamp(1.0 / max_ratio, max_ratio))
                    })
                    .unwrap_or(1.0);
                // Keep strong tie-break to original order while letting highly rated tracks float up gently.
                let rank = idx as f64 / boost;
                (idx, rank, k)
            })
            .collect();
        scored.sort_by(|a, b| {
            a.1.partial_cmp(&b.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.0.cmp(&b.0))
        });
        work = scored.into_iter().map(|(_, _, k)| k).collect();
    }

    // Stage 2: artist / album separation.
    let sep = &cfg.smart_rotation.separation;
    if sep.enabled {
        work = order_keys_with_separation(
            &work,
            |k| {
                meta_of(k).map(|m| RotationMeta {
                    artist: m.artist,
                    album: m.album,
                })
            },
            SeparationPolicy {
                enabled: sep.enabled,
                artist_window: sep.artist_window,
                album_window: sep.album_window,
                relax_on_empty: sep.relax_on_empty,
            },
        );
    }

    // Stage 3: soft energy continuity.
    let energy_cfg = &cfg.smart_rotation.energy_bias;
    if energy_cfg.enabled {
        work = order_by_energy_continuity(
            &work,
            |k| meta_of(k).and_then(|m| m.energy),
            energy_cfg.max_jump,
        );
    }

    // Stage 4: optional Camelot harmonic mixing (profile override > global flag).
    let harmonic_on = profile
        .music
        .harmonic_sequencing
        .unwrap_or(cfg.harmonic_sequencing);
    if harmonic_on {
        work = crate::harmonic::order_keys_harmonically(
            &work,
            |k| {
                meta_of(k).map(|m| crate::harmonic::HarmonicMeta {
                    musical_key: m.musical_key,
                    key_scale: m.key_scale,
                })
            },
            true,
        );
    }
    work
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separates_repeated_artists() {
        let keys = vec!["a1".into(), "a2".into(), "b".into()];
        let ordered = order_keys_with_separation(
            &keys,
            |k| {
                Some(RotationMeta {
                    artist: if k.starts_with('a') {
                        "Alpha".into()
                    } else {
                        "Beta".into()
                    },
                    album: k.into(),
                })
            },
            SeparationPolicy::default(),
        );
        assert_eq!(ordered, vec!["a1", "b", "a2"]);
    }

    #[test]
    fn smooths_energy_jumps() {
        let keys = vec!["low".into(), "high".into(), "mid".into()];
        let ordered = order_by_energy_continuity(
            &keys,
            |k| match k {
                "low" => Some(0.2),
                "mid" => Some(0.45),
                "high" => Some(0.9),
                _ => None,
            },
            0.35,
        );
        assert_eq!(ordered, vec!["low", "mid", "high"]);
    }

    #[test]
    fn smart_rotation_applies_harmonic_when_enabled() {
        let mut cfg = mp_config::RadioConfig {
            harmonic_sequencing: true,
            ..Default::default()
        };
        cfg.smart_rotation.separation.enabled = false;
        cfg.smart_rotation.energy_bias.enabled = false;
        cfg.rating_weight.enabled = false;
        let prof = cfg.profiles["lobby"].clone();
        let keys = vec!["c".into(), "fsharp".into(), "g".into()];
        let ordered = order_smart_rotation(
            &keys,
            |k| match k {
                "c" => Some(SmartTrackMeta {
                    musical_key: Some("C".into()),
                    key_scale: Some("major".into()),
                    ..Default::default()
                }),
                "fsharp" => Some(SmartTrackMeta {
                    musical_key: Some("F#".into()),
                    key_scale: Some("major".into()),
                    ..Default::default()
                }),
                "g" => Some(SmartTrackMeta {
                    musical_key: Some("G".into()),
                    key_scale: Some("major".into()),
                    ..Default::default()
                }),
                _ => None,
            },
            &cfg,
            &prof,
        );
        assert_eq!(ordered, vec!["c", "g", "fsharp"]);
    }
}
