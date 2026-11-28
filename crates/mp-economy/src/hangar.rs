// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Ship catalog fuzzy matching and `Ship_List.md` markdown parser/generator
//! for `!ships` hangars and secret doctrine fleet projection.

use std::collections::BTreeMap;

/// Built-in canonical Star Citizen hull names so `!ships` fuzzy matching
/// stays accurate even when external APIs (`sc-trade` / `sc-wiki`) are offline.
pub const SEED_SHIP_NAMES: &[&str] = &[
    "100i",
    "125a",
    "135c",
    "300i",
    "315p",
    "325a",
    "350r",
    "400i",
    "600i Explorer",
    "600i Touring",
    "890 Jump",
    "A1 Spirit",
    "A2 Hercules Starlifter",
    "Apollo Medivac",
    "Apollo Triage",
    "Ares Inferno",
    "Ares Ion",
    "Arrastra",
    "Arrow",
    "ATLS",
    "Aurora CL",
    "Aurora ES",
    "Aurora LN",
    "Aurora LX",
    "Aurora MR",
    "Avenger Stalker",
    "Avenger Titan",
    "Avenger Warlock",
    "Ballista",
    "Banu Merchantman",
    "Blade",
    "Buccaneer",
    "C1 Spirit",
    "C2 Hercules Starlifter",
    "C8 Pisces",
    "C8R Pisces Rescue",
    "C8X Pisces Expedition",
    "Carrack",
    "Caterpillar",
    "Centurion",
    "Constellation Andromeda",
    "Constellation Aquila",
    "Constellation Phoenix",
    "Constellation Taurus",
    "Corsair",
    "Crucible",
    "Cutlass Black",
    "Cutlass Blue",
    "Cutlass Red",
    "Cutlass Steel",
    "Cutter",
    "Cutter Rambler",
    "Cutter Scout",
    "Cyclone",
    "Defender",
    "E1 Spirit",
    "Eclipse",
    "Endeavor",
    "Expanse",
    "F7A Hornet Mk II",
    "F7C Hornet Mk II",
    "F7C-M Super Hornet",
    "F8C Lightning",
    "Firebird",
    "Fortune",
    "Freelancer",
    "Freelancer DUR",
    "Freelancer MAX",
    "Freelancer MIS",
    "Fury",
    "Fury LX",
    "Fury MX",
    "Galaxy",
    "Gladiator",
    "Gladius",
    "Golem",
    "Guardian",
    "Hammerhead",
    "Hawk",
    "Herald",
    "Hull A",
    "Hull B",
    "Hull C",
    "Hull D",
    "Hull E",
    "Hurricane",
    "Idris-M",
    "Idris-P",
    "Intrepid",
    "Ironclad",
    "Ironclad Assault",
    "Javelin",
    "Khartu-al",
    "Kraken",
    "Kraken Privateer",
    "Legionnaire",
    "Liberator",
    "M2 Hercules Starlifter",
    "M50",
    "Mantis",
    "Mercury Star Runner",
    "MOLE",
    "MPUV Cargo",
    "MPUV Tractor",
    "Mule",
    "Mustang Alpha",
    "Mustang Beta",
    "Mustang Delta",
    "Mustang Gamma",
    "Nautilus",
    "Nomad",
    "Nova",
    "Nursa",
    "Odyssey",
    "Orion",
    "Paladin",
    "Perseus",
    "Pioneer",
    "Polaris",
    "Prospector",
    "Prowler",
    "Pulse",
    "RAFT",
    "Railen",
    "Razor",
    "Reclaimer",
    "Redeemer",
    "Reliant Kore",
    "Reliant Tana",
    "Retaliator",
    "ROC",
    "ROC-DS",
    "Sabre",
    "Sabre Firebird",
    "Sabre Peregrine",
    "San'tok.yai",
    "Scorpius",
    "Scorpius Antares",
    "Spartan",
    "SRV",
    "Starfarer",
    "Starfarer Gemini",
    "Starlancer MAX",
    "Starlancer TAC",
    "Storm",
    "STV",
    "Syulen",
    "Talon",
    "Terrapin",
    "Terrapin Medic",
    "Ursa",
    "Ursa Medivac",
    "Valkyrie",
    "Vanguard Harbinger",
    "Vanguard Hoplite",
    "Vanguard Sentinel",
    "Vanguard Warden",
    "Vulcan",
    "Vulture",
    "Zeus Mk II CL",
    "Zeus Mk II ES",
    "Zeus Mk II MR",
];

const COMMUNITY_ALIASES: &[(&str, &str)] = &[
    ("msr", "Mercury Star Runner"),
    ("c2", "C2 Hercules Starlifter"),
    ("m2", "M2 Hercules Starlifter"),
    ("a2", "A2 Hercules Starlifter"),
    ("cat", "Caterpillar"),
    ("connie", "Constellation Andromeda"),
    ("connie taurus", "Constellation Taurus"),
    ("taurus", "Constellation Taurus"),
    ("andromeda", "Constellation Andromeda"),
    ("aquila", "Constellation Aquila"),
    ("phoenix", "Constellation Phoenix"),
    ("cutty", "Cutlass Black"),
    ("cutty black", "Cutlass Black"),
    ("cutty red", "Cutlass Red"),
    ("cutty blue", "Cutlass Blue"),
    ("bmm", "Banu Merchantman"),
    ("f8c", "F8C Lightning"),
    ("f7a", "F7A Hornet Mk II"),
    ("f7c", "F7C Hornet Mk II"),
    ("super hornet", "F7C-M Super Hornet"),
    ("max", "Freelancer MAX"),
    ("tac", "Starlancer TAC"),
    ("c8r", "C8R Pisces Rescue"),
    ("c8x", "C8X Pisces Expedition"),
    ("zeus cl", "Zeus Mk II CL"),
    ("zeus es", "Zeus Mk II ES"),
    ("zeus mr", "Zeus Mk II MR"),
    ("titan", "Avenger Titan"),
];

fn normalize_key(s: &str) -> String {
    s.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() {
                c.to_ascii_lowercase()
            } else {
                ' '
            }
        })
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn levenshtein(a: &str, b: &str) -> usize {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    if a.is_empty() {
        return b.len();
    }
    if b.is_empty() {
        return a.len();
    }
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    let mut curr = vec![0usize; b.len() + 1];
    for (i, &ca) in a.iter().enumerate() {
        curr[0] = i + 1;
        for (j, &cb) in b.iter().enumerate() {
            let cost = usize::from(ca != cb);
            curr[j + 1] = (prev[j + 1] + 1)
                .min(curr[j] + 1)
                .min(prev[j] + cost);
        }
        std::mem::swap(&mut prev, &mut curr);
    }
    prev[b.len()]
}

fn score_ship_match(query_norm: &str, cand_norm: &str) -> i32 {
    if query_norm.is_empty() || cand_norm.is_empty() {
        return 0;
    }
    if cand_norm == query_norm {
        return 100;
    }
    if cand_norm.starts_with(query_norm) {
        return 88;
    }
    // Token-aligned match (e.g. "prospector" in "misc prospector").
    let q_tokens: Vec<&str> = query_norm.split(' ').collect();
    let c_tokens: Vec<&str> = cand_norm.split(' ').collect();
    if q_tokens.iter().all(|qt| c_tokens.contains(qt)) {
        let len_penalty = (c_tokens.len().saturating_sub(q_tokens.len()) as i32) * 3;
        return (84 - len_penalty).max(66);
    }
    if cand_norm.contains(query_norm) && query_norm.len() >= 3 {
        return 68;
    }
    if q_tokens.len() > 1 && q_tokens.iter().all(|qt| cand_norm.contains(qt)) {
        return 62;
    }
    // Typo tolerance via normalized Levenshtein on full string or individual candidate tokens.
    let max_len = query_norm.len().max(cand_norm.len());
    if max_len >= 4 {
        let dist = levenshtein(query_norm, cand_norm);
        let sim = ((max_len.saturating_sub(dist)) as f64 / max_len as f64 * 100.0).round() as i32;
        if sim >= 60 {
            return (sim - 10).min(78);
        }
    }
    if q_tokens.len() == 1 && query_norm.len() >= 4 {
        let mut best_tok = 0i32;
        for tok in &c_tokens {
            let m = query_norm.len().max(tok.len());
            if m < 4 {
                continue;
            }
            let dist = levenshtein(query_norm, tok);
            let sim = ((m.saturating_sub(dist)) as f64 / m as f64 * 100.0).round() as i32;
            if sim >= 75 {
                best_tok = best_tok.max((sim - 18).min(70));
            }
        }
        return best_tok;
    }
    0
}

/// Fuzzy-match a raw user ship query against candidate catalog names.
pub fn fuzzy_best_ship_match<'a>(
    query: &str,
    candidates: &'a [String],
    min_score: i32,
) -> Option<&'a str> {
    let q_norm = normalize_key(query);
    if q_norm.is_empty() {
        return None;
    }
    // Expand known Star Citizen community shorthands first.
    let expanded = COMMUNITY_ALIASES
        .iter()
        .find(|(alias, _)| *alias == q_norm)
        .map(|(_, full)| normalize_key(full));
    let effective_q = expanded.as_deref().unwrap_or(&q_norm);

    let mut best: Option<(&'a str, i32)> = None;
    for cand in candidates {
        let c_norm = normalize_key(cand);
        let s = score_ship_match(effective_q, &c_norm);
        if s >= min_score {
            match best {
                Some((prev_name, prev_s)) => {
                    if s > prev_s || (s == prev_s && cand.len() < prev_name.len()) {
                        best = Some((cand.as_str(), s));
                    }
                }
                None => best = Some((cand.as_str(), s)),
            }
        }
    }
    best.map(|(n, _)| n)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShipListEntry {
    pub callsign: String,
    pub ship_name: String,
    pub qty: i64,
    pub notes: Option<String>,
    pub section: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShipListExportRow {
    pub callsign: String,
    pub display_name: Option<String>,
    pub ship_name: String,
    pub qty: i64,
    pub notes: Option<String>,
}

/// Strip trailing `#tag` clusters, backticks, trailing `*italic*` notes, and
/// split `" - LTI ..."` into `(name, notes)`.
pub fn clean_ship_name(raw: &str) -> (String, Option<String>) {
    let mut s = raw.trim().to_string();

    // Iteratively drop trailing italic notes (`*(New — …)*`) and trailing
    // backticked or bare hashtag clusters (`` `#capital #missile` ``) in any order.
    loop {
        let before = s.clone();
        let trimmed = s.trim_end();

        if let Some(without_star) = trimmed.strip_suffix('*')
            && let Some(open) = without_star.rfind('*')
        {
            let prefix = without_star[..open].trim_end_matches('*').trim_end();
            if !prefix.is_empty() {
                s = prefix.to_string();
                continue;
            }
        }

        if let Some(without_tick) = trimmed.strip_suffix('`')
            && let Some(open) = without_tick.rfind('`')
        {
            let inside = without_tick[open + 1..].trim();
            if !inside.is_empty() && inside.split_whitespace().all(is_hashtag) {
                s = without_tick[..open].trim_end().to_string();
                continue;
            }
        }

        if let Some((head, tail)) = trimmed.rsplit_once(char::is_whitespace)
            && is_hashtag(tail)
        {
            s = head.trim_end().to_string();
            continue;
        }

        if s == before {
            break;
        }
    }

    s = s.replace('`', "").trim().to_string();

    // Split `" - LTI..."` into `(name, Some(notes))`.
    let mut notes = None;
    if let Some(idx) = find_lti_separator(&s) {
        let left = s[..idx].trim().to_string();
        let right = s[idx + 3..].trim().to_string();
        if !left.is_empty() && !right.is_empty() {
            s = left;
            notes = Some(right);
        }
    }

    (s.trim().to_string(), notes)
}

fn is_hashtag(tok: &str) -> bool {
    tok.starts_with('#')
        && tok.len() >= 2
        && tok[1..]
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn find_lti_separator(s: &str) -> Option<usize> {
    let bytes = s.as_bytes();
    for i in 0..bytes.len().saturating_sub(5) {
        if &bytes[i..i + 3] == b" - " {
            let after = &s[i + 3..];
            let starts_lti = after.len() >= 3
                && after[..3].eq_ignore_ascii_case("lti")
                && after
                    .as_bytes()
                    .get(3)
                    .is_none_or(|b| !b.is_ascii_alphanumeric());
            if starts_lti {
                return Some(i);
            }
        }
    }
    None
}

/// Parse hangar lines from `Ship_List.md`.
///
/// Supported line shapes:
/// - `- **(GCV)** Polaris - LTI \`#capital #missile\``
/// - `- **(GCV)** 5× Aurora MK I SE`
/// - `- **(TER)** Paladin \`#tank #heavy\``
pub fn parse_ship_list_markdown(md: &str) -> Vec<ShipListEntry> {
    let mut entries = Vec::new();
    let mut section = "General".to_string();

    for raw in md.lines() {
        let trimmed = raw.trim();
        if let Some(h) = trimmed
            .strip_prefix("### ")
            .or_else(|| trimmed.strip_prefix("## "))
        {
            let title = h.trim();
            if !title.is_empty() {
                section = title.to_string();
            }
            continue;
        }
        let Some(rest) = trimmed.strip_prefix('-') else {
            continue;
        };
        let rest = rest.trim_start();
        let Some(after_open) = rest.strip_prefix("**(") else {
            continue;
        };
        let Some(close) = after_open.find(")**") else {
            continue;
        };
        let callsign = after_open[..close].trim().to_ascii_uppercase();
        if callsign.is_empty() {
            continue;
        }
        let body = after_open[close + 3..].trim();
        if body.is_empty() {
            continue;
        }
        let (qty, tail) = split_leading_qty(body);
        let (ship_name, notes) = clean_ship_name(tail);
        if ship_name.is_empty() {
            continue;
        }
        entries.push(ShipListEntry {
            callsign,
            ship_name,
            qty,
            notes,
            section: section.clone(),
        });
    }
    entries
}

fn split_leading_qty(body: &str) -> (i64, &str) {
    let digit_end = body
        .bytes()
        .take_while(|b| b.is_ascii_digit())
        .count();
    if digit_end == 0 {
        return (1, body);
    }
    let after_digits = body[digit_end..].trim_start();
    let after_mult = after_digits
        .strip_prefix('x')
        .or_else(|| after_digits.strip_prefix('X'))
        .or_else(|| after_digits.strip_prefix('×'));
    let Some(after_mult) = after_mult else {
        return (1, body);
    };
    let rest = after_mult.trim_start();
    if rest.is_empty() {
        return (1, body);
    }
    let qty = body[..digit_end].parse::<i64>().unwrap_or(1).max(1);
    (qty, rest)
}

/// Build secret-classified `Ship_List.md` from hangar export rows.
pub fn generate_ship_list_markdown(rows: &[ShipListExportRow], date_ymd: &str) -> String {
    let mut by_cs: BTreeMap<String, Vec<&ShipListExportRow>> = BTreeMap::new();
    let mut total: i64 = 0;
    for r in rows {
        let cs = if r.callsign.trim().is_empty() {
            "?".to_string()
        } else {
            r.callsign.trim().to_ascii_uppercase()
        };
        total += r.qty;
        by_cs.entry(cs).or_default().push(r);
    }

    let mut lines: Vec<String> = vec![
        "---".into(),
        "classification: secret".into(),
        "tags: [intel, fleet-ops]".into(),
        "---".into(),
        String::new(),
        "# Org Fleet List".into(),
        format!("**Last Updated:** {date_ymd}"),
        "**Source:** hangar DB (auto)".into(),
        format!("**Total Ships:** ~{total}"),
        format!("**Members with hangars:** {}", by_cs.len()),
        String::new(),
        "## By member".into(),
        String::new(),
    ];

    for (cs, mut ships) in by_cs {
        let label = ships
            .first()
            .and_then(|s| s.display_name.as_deref())
            .filter(|d| !d.trim().is_empty())
            .map(|d| format!("{cs} — {d}"))
            .unwrap_or_else(|| cs.clone());
        lines.push(format!("### ({cs}) {label}"));
        ships.sort_by_key(|a| a.ship_name.to_lowercase());
        for s in ships {
            let qty_prefix = if s.qty > 1 {
                format!("{}× ", s.qty)
            } else {
                String::new()
            };
            let note = s
                .notes
                .as_deref()
                .filter(|n| !n.trim().is_empty())
                .map(|n| format!(" - {n}"))
                .unwrap_or_default();
            lines.push(format!("- **({cs})** {qty_prefix}{}{note}", s.ship_name));
        }
        lines.push(String::new());
    }

    lines.push("---".into());
    lines.push(String::new());
    lines.push("**Notes:**".into());
    lines.push(
        "- Generated from `!ships` hangar data — edit via hangar commands, then reindex.".into(),
    );
    lines.push("- LTI and pledge notes preserved when present.".into());
    lines.push("- Classification **secret** — rank-gated doctrine retrieval.".into());
    lines.push(String::new());

    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fuzzy_matcher_resolves_abbreviations_substrings_and_typos() {
        let catalog: Vec<String> = SEED_SHIP_NAMES.iter().map(|s| (*s).to_string()).collect();
        assert_eq!(
            fuzzy_best_ship_match("MSR", &catalog, 50),
            Some("Mercury Star Runner")
        );
        assert_eq!(
            fuzzy_best_ship_match("c2", &catalog, 50),
            Some("C2 Hercules Starlifter")
        );
        assert_eq!(
            fuzzy_best_ship_match("Prospctor", &catalog, 50),
            Some("Prospector")
        );
        assert_eq!(
            fuzzy_best_ship_match("Polaris", &catalog, 50),
            Some("Polaris")
        );
        assert_eq!(fuzzy_best_ship_match("xyzzy-unknown-hull", &catalog, 50), None);
    }

    #[test]
    fn clean_and_parse_ship_list_markdown_handles_tags_qty_and_lti() {
        let md = r#"---
classification: secret
---

# Org Fleet List

## Capital & Combat
- **(GCV)** Polaris - LTI `#capital #missile`
- **(gcv)** 5× Aurora MR
- **(TER)** Paladin `#tank #heavy` *(New — pledged)*
"#;
        let entries = parse_ship_list_markdown(md);
        assert_eq!(entries.len(), 3);
        assert_eq!(entries[0].callsign, "GCV");
        assert_eq!(entries[0].ship_name, "Polaris");
        assert_eq!(entries[0].qty, 1);
        assert_eq!(entries[0].notes.as_deref(), Some("LTI"));
        assert_eq!(entries[0].section, "Capital & Combat");

        assert_eq!(entries[1].callsign, "GCV");
        assert_eq!(entries[1].ship_name, "Aurora MR");
        assert_eq!(entries[1].qty, 5);

        assert_eq!(entries[2].callsign, "TER");
        assert_eq!(entries[2].ship_name, "Paladin");
        assert_eq!(entries[2].notes, None);
    }

    #[test]
    fn generate_and_reparse_ship_list_roundtrip() {
        let rows = vec![
            ShipListExportRow {
                callsign: "GCV".into(),
                display_name: Some("Lane".into()),
                ship_name: "Polaris".into(),
                qty: 1,
                notes: Some("LTI".into()),
            },
            ShipListExportRow {
                callsign: "GCV".into(),
                display_name: Some("Lane".into()),
                ship_name: "Prospector".into(),
                qty: 2,
                notes: None,
            },
        ];
        let md = generate_ship_list_markdown(&rows, "2026-11-28");
        assert!(md.contains("classification: secret"));
        assert!(md.contains("**Total Ships:** ~3"));
        let reparsed = parse_ship_list_markdown(&md);
        assert_eq!(reparsed.len(), 2);
        assert_eq!(reparsed[0].ship_name, "Polaris");
        assert_eq!(reparsed[0].notes.as_deref(), Some("LTI"));
        assert_eq!(reparsed[1].ship_name, "Prospector");
        assert_eq!(reparsed[1].qty, 2);
    }
}
