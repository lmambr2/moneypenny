// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! OQ5 — Camelot-style harmonic ordering of a music pool window.
//! Port of `bot/src/radio/harmonic.ts`.

#[derive(Debug, Clone, Default)]
pub struct HarmonicMeta {
    pub musical_key: Option<String>,
    pub key_scale: Option<String>,
}

fn major_camelot(root: &str) -> Option<&'static str> {
    match root {
        "C" => Some("8B"),
        "G" => Some("9B"),
        "D" => Some("10B"),
        "A" => Some("11B"),
        "E" => Some("12B"),
        "B" => Some("1B"),
        "F#" | "Gb" => Some("2B"),
        "Db" | "C#" => Some("3B"),
        "Ab" | "G#" => Some("4B"),
        "Eb" | "D#" => Some("5B"),
        "Bb" | "A#" => Some("6B"),
        "F" => Some("7B"),
        _ => None,
    }
}

fn minor_camelot(root: &str) -> Option<&'static str> {
    match root {
        "A" => Some("8A"),
        "E" => Some("9A"),
        "B" => Some("10A"),
        "F#" | "Gb" => Some("11A"),
        "C#" | "Db" => Some("12A"),
        "G#" | "Ab" => Some("1A"),
        "D#" | "Eb" => Some("2A"),
        "A#" | "Bb" => Some("3A"),
        "F" => Some("4A"),
        "C" => Some("5A"),
        "G" => Some("6A"),
        "D" => Some("7A"),
        _ => None,
    }
}

fn normalize_root(k: &str) -> Option<String> {
    let trimmed = k.trim();
    let mut chars = trimmed.chars();
    let first = chars.next()?;
    if !matches!(first, 'A'..='G' | 'a'..='g') {
        return None;
    }
    let letter = first.to_ascii_uppercase();
    let acc = match chars.next() {
        Some('#') | Some('♯') => "#",
        Some('b') | Some('♭') => "b",
        _ => "",
    };
    let root = match (letter, acc) {
        ('A', "#") => "Bb".into(),
        ('D', "#") => "Eb".into(),
        ('G', "#") => "Ab".into(),
        _ => format!("{letter}{acc}"),
    };
    Some(root)
}

/// Convert a musical key (`"C"`, `"F#"`, `"Am"`, or Camelot `"8A"`) + optional scale
/// (`"major"` / `"minor"`) into a Camelot code (`"1A".."12A"`, `"1B".."12B"`).
pub fn to_camelot(musical_key: Option<&str>, key_scale: Option<&str>) -> Option<&'static str> {
    let raw = musical_key?.trim();
    if raw.is_empty() {
        return None;
    }
    // Accept direct Camelot input like "8A" or "12B".
    if let Some((num, letter)) = parse_camelot(raw) {
        return camelot_static(num, letter);
    }
    let root = normalize_root(raw)?;
    let trailing_minor = {
        let rest = raw.trim_start_matches(|c: char| {
            c.is_ascii_alphabetic() && matches!(c.to_ascii_uppercase(), 'A'..='G')
        });
        let after_acc = rest.trim_start_matches(['#', 'b', '♯', '♭']);
        let lower = after_acc.trim().to_ascii_lowercase();
        lower == "m" || lower == "min" || lower == "minor"
    };
    let scale_minor = key_scale.is_some_and(|s| {
        let l = s.trim().to_ascii_lowercase();
        l == "minor" || l == "min" || l == "m"
    });
    if scale_minor || (key_scale.is_none() && trailing_minor) {
        minor_camelot(&root)
    } else {
        major_camelot(&root)
    }
}

fn parse_camelot(code: &str) -> Option<(u8, char)> {
    let s = code.trim();
    if s.len() < 2 || s.len() > 3 {
        return None;
    }
    let last = s.chars().last()?.to_ascii_uppercase();
    if last != 'A' && last != 'B' {
        return None;
    }
    let num: u8 = s[..s.len() - 1].parse().ok()?;
    if (1..=12).contains(&num) {
        Some((num, last))
    } else {
        None
    }
}

fn camelot_static(num: u8, letter: char) -> Option<&'static str> {
    match (num, letter) {
        (1, 'A') => Some("1A"),
        (2, 'A') => Some("2A"),
        (3, 'A') => Some("3A"),
        (4, 'A') => Some("4A"),
        (5, 'A') => Some("5A"),
        (6, 'A') => Some("6A"),
        (7, 'A') => Some("7A"),
        (8, 'A') => Some("8A"),
        (9, 'A') => Some("9A"),
        (10, 'A') => Some("10A"),
        (11, 'A') => Some("11A"),
        (12, 'A') => Some("12A"),
        (1, 'B') => Some("1B"),
        (2, 'B') => Some("2B"),
        (3, 'B') => Some("3B"),
        (4, 'B') => Some("4B"),
        (5, 'B') => Some("5B"),
        (6, 'B') => Some("6B"),
        (7, 'B') => Some("7B"),
        (8, 'B') => Some("8B"),
        (9, 'B') => Some("9B"),
        (10, 'B') => Some("10B"),
        (11, 'B') => Some("11B"),
        (12, 'B') => Some("12B"),
        _ => None,
    }
}

/// Adjacent Camelot codes: exact match, same number A↔B, or ±1 on same ring (12↔1 wraps).
pub fn camelot_compatible(a: &str, b: &str) -> bool {
    let Some((na, la)) = parse_camelot(a) else {
        return false;
    };
    let Some((nb, lb)) = parse_camelot(b) else {
        return false;
    };
    if na == nb {
        return true; // exact match or relative major/minor
    }
    if la == lb {
        let diff = na.abs_diff(nb);
        let wrap = diff.min(12 - diff);
        return wrap == 1;
    }
    false
}

/// Greedy nearest-neighbor harmonic ordering starting from the first keyed track.
/// Tracks without keys trail at the end in original order.
pub fn order_keys_harmonically(
    keys: &[String],
    meta_of: impl Fn(&str) -> Option<HarmonicMeta>,
    enabled: bool,
) -> Vec<String> {
    if !enabled || keys.len() <= 1 {
        return keys.to_vec();
    }
    let mut with_code: Vec<(String, &'static str)> = Vec::new();
    let mut no_key: Vec<String> = Vec::new();
    for k in keys {
        let code = meta_of(k)
            .and_then(|m| to_camelot(m.musical_key.as_deref(), m.key_scale.as_deref()));
        if let Some(c) = code {
            with_code.push((k.clone(), c));
        } else {
            no_key.push(k.clone());
        }
    }
    if with_code.len() <= 1 {
        return keys.to_vec();
    }

    let mut ordered: Vec<(String, &'static str)> = Vec::with_capacity(with_code.len());
    ordered.push(with_code.remove(0));
    while !with_code.is_empty() {
        let last_code = ordered.last().unwrap().1;
        let last_ring = last_code.as_bytes().last().copied();
        let mut best_idx = 0usize;
        let mut best_score = -1i32;
        for (i, (_, code)) in with_code.iter().enumerate() {
            let score = if camelot_compatible(last_code, code) {
                2
            } else if code.as_bytes().last().copied() == last_ring {
                1
            } else {
                0
            };
            if score > best_score {
                best_score = score;
                best_idx = i;
            }
        }
        ordered.push(with_code.remove(best_idx));
    }

    let mut out: Vec<String> = ordered.into_iter().map(|(k, _)| k).collect();
    out.extend(no_key);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_major_minor_and_enharmonics() {
        assert_eq!(to_camelot(Some("C"), Some("major")), Some("8B"));
        assert_eq!(to_camelot(Some("A"), Some("minor")), Some("8A"));
        assert_eq!(to_camelot(Some("Am"), None), Some("8A"));
        assert_eq!(to_camelot(Some("F♯"), Some("major")), Some("2B"));
        assert_eq!(to_camelot(Some("G#"), Some("minor")), Some("1A"));
        assert_eq!(to_camelot(Some("12A"), None), Some("12A"));
    }

    #[test]
    fn camelot_wheel_wraps_12_to_1_and_flips_relative() {
        assert!(camelot_compatible("12A", "1A"));
        assert!(camelot_compatible("1B", "12B"));
        assert!(camelot_compatible("8A", "8B"));
        assert!(camelot_compatible("8A", "9A"));
        assert!(!camelot_compatible("8A", "10A"));
        assert!(!camelot_compatible("8A", "9B"));
    }

    #[test]
    fn orders_harmonically_and_trails_unkeyed() {
        let keys = vec!["k1".into(), "k2".into(), "k3".into(), "u1".into()];
        let ordered = order_keys_harmonically(
            &keys,
            |k| match k {
                "k1" => Some(HarmonicMeta {
                    musical_key: Some("C".into()),
                    key_scale: Some("major".into()),
                }), // 8B
                "k2" => Some(HarmonicMeta {
                    musical_key: Some("F#".into()),
                    key_scale: Some("major".into()),
                }), // 2B (far)
                "k3" => Some(HarmonicMeta {
                    musical_key: Some("G".into()),
                    key_scale: Some("major".into()),
                }), // 9B (adjacent to 8B)
                _ => None,
            },
            true,
        );
        assert_eq!(ordered, vec!["k1", "k3", "k2", "u1"]);
    }
}
