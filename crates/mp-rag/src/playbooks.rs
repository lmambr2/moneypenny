// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Procedural playbook memory (port of `bot/src/memory/playbooks.ts`, L-PB-1).
//! Captures reusable tool-call workflows (tool names only — NEVER arguments or secrets)
//! and retrieves relevant procedural hints for future turns.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

const MAX_PLAYBOOKS: usize = 200;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct PlaybookEntry {
    pub id: String,
    pub intent_summary: String,
    pub tool_names: Vec<String>,
    pub outcome_summary: String,
    pub created_at: i64,
    pub use_count: u32,
}

/// Strip secrets, tokens, keys, passwords, and long hex blobs (L-PB-1 invariant).
pub fn strip_secrets(raw: &str) -> String {
    let mut out = Vec::new();
    for tok in raw.split_whitespace() {
        let lower = tok.to_ascii_lowercase();
        let is_secret = lower.starts_with("sk-")
            || lower.starts_with("ghp_")
            || lower.starts_with("gho_")
            || lower.starts_with("glpat-")
            || lower.starts_with("xoxb-")
            || lower.starts_with("bearer")
            || lower.contains("password=")
            || lower.contains("token=")
            || lower.contains("apikey=")
            || lower.contains("api_key=")
            || lower.contains("secret=")
            || (tok.len() >= 32 && tok.chars().all(|c| c.is_ascii_hexdigit()))
            || (tok.len() >= 40
                && tok
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.'));
        if is_secret {
            out.push("[REDACTED]");
        } else if let Some(scheme) = tok.find("://")
            && let Some(at) = tok[scheme + 3..].find('@')
        {
            let host = &tok[scheme + 3 + at + 1..];
            out.push("[URL]");
            let _ = host;
        } else {
            out.push(tok);
        }
    }
    let joined = out.join(" ");
    joined.chars().take(240).collect()
}

pub struct PlaybookStore {
    path: PathBuf,
    entries: Mutex<Vec<PlaybookEntry>>,
}

impl PlaybookStore {
    pub fn open(data_dir: &Path) -> Self {
        let path = data_dir.join("playbooks.json");
        let entries = std::fs::read_to_string(&path)
            .ok()
            .and_then(|raw| serde_json::from_str::<Vec<PlaybookEntry>>(&raw).ok())
            .unwrap_or_default();
        Self {
            path,
            entries: Mutex::new(entries),
        }
    }

    pub fn in_memory() -> Self {
        Self {
            path: PathBuf::new(),
            entries: Mutex::new(Vec::new()),
        }
    }

    pub fn list(&self) -> Vec<PlaybookEntry> {
        self.entries
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    /// Record a completed procedural workflow. Only sanitized tool names and secret-stripped
    /// summaries are stored (never raw tool arguments).
    pub fn record(
        &self,
        intent: &str,
        tool_names: &[String],
        outcome: &str,
    ) -> Option<PlaybookEntry> {
        let clean_intent = strip_secrets(intent.trim());
        if clean_intent.is_empty() || tool_names.is_empty() {
            return None;
        }
        let clean_tools: Vec<String> = tool_names
            .iter()
            .map(|t| {
                t.chars()
                    .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-' || *c == '.')
                    .take(48)
                    .collect::<String>()
            })
            .filter(|t| !t.is_empty())
            .take(8)
            .collect();
        if clean_tools.is_empty() {
            return None;
        }
        let clean_outcome = strip_secrets(outcome.trim());
        let now = now_ms();

        let mut g = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        // Dedupe by normalized intent + tool chain.
        if let Some(existing) = g.iter_mut().find(|e| {
            e.tool_names == clean_tools
                && e.intent_summary.eq_ignore_ascii_case(&clean_intent)
        }) {
            existing.use_count = existing.use_count.saturating_add(1);
            existing.outcome_summary = clean_outcome;
            let cloned = existing.clone();
            self.save_locked(&g);
            return Some(cloned);
        }

        let id = format!("pb-{now}-{}", g.len());
        let entry = PlaybookEntry {
            id,
            intent_summary: clean_intent,
            tool_names: clean_tools,
            outcome_summary: clean_outcome,
            created_at: now,
            use_count: 1,
        };
        g.push(entry.clone());
        if g.len() > MAX_PLAYBOOKS {
            let excess = g.len() - MAX_PLAYBOOKS;
            g.drain(..excess);
        }
        self.save_locked(&g);
        Some(entry)
    }

    pub fn delete(&self, id: &str) -> bool {
        let mut g = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        let before = g.len();
        g.retain(|e| e.id != id);
        let removed = g.len() != before;
        if removed {
            self.save_locked(&g);
        }
        removed
    }

    pub fn search(&self, query: &str, limit: usize) -> Vec<PlaybookEntry> {
        let q_toks = query_tokens(query);
        if q_toks.is_empty() || limit == 0 {
            return Vec::new();
        }
        let g = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        let mut scored: Vec<(f64, PlaybookEntry)> = g
            .iter()
            .filter_map(|e| {
                let hay = format!("{} {}", e.intent_summary, e.tool_names.join(" "));
                let e_toks = query_tokens(&hay);
                let hits = q_toks.iter().filter(|t| e_toks.contains(*t)).count();
                if hits == 0 {
                    return None;
                }
                let score = (hits as f64 / q_toks.len() as f64)
                    + (e.use_count.min(10) as f64 * 0.02);
                Some((score, e.clone()))
            })
            .collect();
        scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        scored.into_iter().take(limit).map(|(_, e)| e).collect()
    }

    pub fn format_hints(&self, query: &str, limit: usize) -> Option<String> {
        let hits = self.search(query, limit);
        if hits.is_empty() {
            return None;
        }
        let lines: Vec<String> = hits
            .into_iter()
            .map(|e| {
                format!(
                    "- Intent: {} -> tools: [{}] ({})",
                    e.intent_summary,
                    e.tool_names.join(", "),
                    e.outcome_summary
                )
            })
            .collect();
        Some(format!("Relevant procedural playbooks:\n{}", lines.join("\n")))
    }

    fn save_locked(&self, entries: &[PlaybookEntry]) {
        if self.path.as_os_str().is_empty() {
            return;
        }
        if let Some(parent) = self.path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let Ok(json) = serde_json::to_string_pretty(entries) else {
            return;
        };
        let tmp = self.path.with_extension("json.tmp");
        if std::fs::write(&tmp, format!("{json}\n")).is_ok() {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
            }
            let _ = std::fs::rename(&tmp, &self.path);
        }
    }
}

fn query_tokens(s: &str) -> HashSet<String> {
    s.split(|c: char| !c.is_alphanumeric())
        .map(|w| w.to_ascii_lowercase())
        .filter(|w| w.len() >= 3)
        .collect()
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_api_keys_tokens_and_credentials() {
        let clean = strip_secrets(
            "deploy with sk-1234567890abcdef and password=hunter2 and http://user:secret@host/api",
        );
        assert!(!clean.contains("sk-1234567890abcdef"));
        assert!(!clean.contains("hunter2"));
        assert!(!clean.contains("secret@"));
        assert!(clean.contains("[REDACTED]"));
    }

    #[test]
    fn records_dedupes_searches_and_deletes_playbooks() {
        let store = PlaybookStore::in_memory();
        let e1 = store
            .record(
                "start combat radio profile",
                &["radio_set".into()],
                "switched to combat",
            )
            .unwrap();
        let e2 = store
            .record(
                "start combat radio profile",
                &["radio_set".into()],
                "switched to combat",
            )
            .unwrap();
        assert_eq!(e1.id, e2.id);
        assert_eq!(e2.use_count, 2);
        let hits = store.search("combat radio", 3);
        assert_eq!(hits.len(), 1);
        assert!(store.format_hints("combat radio", 2).unwrap().contains("radio_set"));
        assert!(store.delete(&e1.id));
        assert!(store.list().is_empty());
    }
}
