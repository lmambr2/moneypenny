// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Star Citizen Wiki API client (`https://api.star-citizen.wiki`).
//! Public JSON only, disk + memory cached, fail-open.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

const DEFAULT_BASE: &str = "https://api.star-citizen.wiki";
const DEFAULT_TTL_MS: u64 = 14 * 24 * 60 * 60 * 1000;
const DEFAULT_TIMEOUT_MS: u64 = 12_000;
const UA: &str =
    "Moneypenny-OrgEconomy/1.0 (+https://github.com; api.star-citizen.wiki client; cache-friendly)";

pub const SC_WIKI_ATTRIBUTION: &str =
    "Game data via Star Citizen Wiki API (api.star-citizen.wiki) — cached. Fan site, not CIG.";

const VALID_KINDS: &[&str] = &["items", "vehicles", "commodities", "blueprints", "locations"];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ScWikiSearchHit {
    pub name: String,
    #[serde(rename = "type", default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub slug: Option<String>,
    #[serde(default)]
    pub class_name: Option<String>,
    #[serde(default)]
    pub api_url: Option<String>,
    #[serde(default)]
    pub web_url: Option<String>,
    #[serde(default)]
    pub classification_label: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct DiskCacheRecord {
    fetched_at_ms: i64,
    ttl_ms: u64,
    data: Value,
}

pub struct ScWikiClient {
    enabled: bool,
    base: String,
    ttl_ms: u64,
    timeout: Duration,
    cache_dir: Option<PathBuf>,
    mem: Mutex<HashMap<String, DiskCacheRecord>>,
}

impl ScWikiClient {
    pub fn from_env() -> Self {
        let enabled = env_on(&["ECONOMY_SCWIKI", "SCWIKI_ENABLED"], true);
        let base = env_url(&["SCWIKI_API_BASE"], DEFAULT_BASE);
        let ttl_ms = std::env::var("SCWIKI_CACHE_TTL_MS")
            .ok()
            .and_then(|s| s.parse::<u64>().ok())
            .filter(|&n| n >= 60_000)
            .unwrap_or(DEFAULT_TTL_MS);
        let timeout_ms = std::env::var("SCWIKI_TIMEOUT_MS")
            .ok()
            .and_then(|s| s.parse::<u64>().ok())
            .filter(|&n| (1_000..=60_000).contains(&n))
            .unwrap_or(DEFAULT_TIMEOUT_MS);
        let cache_dir = resolve_cache_dir();
        Self {
            enabled,
            base,
            ttl_ms,
            timeout: Duration::from_millis(timeout_ms),
            cache_dir,
            mem: Mutex::new(HashMap::new()),
        }
    }

    pub fn with_options(
        enabled: bool,
        base: impl Into<String>,
        cache_dir: Option<PathBuf>,
        ttl_ms: u64,
        timeout: Duration,
    ) -> Self {
        Self {
            enabled,
            base: base.into().trim().trim_end_matches('/').to_string(),
            ttl_ms,
            timeout,
            cache_dir,
            mem: Mutex::new(HashMap::new()),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub fn cache_stats(&self) -> (usize, usize, usize, usize) {
        let now = now_ms();
        let mut files = 0usize;
        let mut fresh = 0usize;
        let mut stale = 0usize;
        let mut bytes = 0usize;

        if let Some(ref dir) = self.cache_dir
            && let Ok(entries) = std::fs::read_dir(dir)
        {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|e| e.to_str()) != Some("json") {
                    continue;
                }
                if let Ok(meta) = entry.metadata() {
                    bytes += meta.len() as usize;
                }
                files += 1;
                if let Ok(raw) = std::fs::read_to_string(&path)
                    && let Ok(rec) = serde_json::from_str::<DiskCacheRecord>(&raw)
                {
                    if is_fresh(&rec, now) {
                        fresh += 1;
                    } else {
                        stale += 1;
                    }
                } else {
                    stale += 1;
                }
            }
            return (files, fresh, stale, bytes);
        }

        let g = self.mem.lock().unwrap_or_else(|e| e.into_inner());
        for rec in g.values() {
            files += 1;
            if is_fresh(rec, now) {
                fresh += 1;
            } else {
                stale += 1;
            }
            bytes += rec.data.to_string().len();
        }
        (files, fresh, stale, bytes)
    }

    /// Network search with memory + disk stale-while-revalidate caching.
    pub async fn search(&self, query: &str) -> Option<Vec<ScWikiSearchHit>> {
        if !self.enabled {
            return None;
        }
        let q = query.trim();
        if q.is_empty() {
            return None;
        }
        let key = format!("search:{}", q.to_ascii_lowercase());
        let cached = self.cache_get(&key);
        if let Some((val, false)) = cached.as_ref()
            && let Ok(hits) = serde_json::from_value::<Vec<ScWikiSearchHit>>(val.clone())
        {
            return Some(hits);
        }

        let url = format!("{}/api/search?filter[query]={}", self.base, urlenc(q));
        match self.fetch_json(&url).await {
            Some(data) => {
                let hits = normalize_search_payload(&data);
                if let Ok(v) = serde_json::to_value(&hits) {
                    self.cache_set(&key, v);
                }
                Some(hits)
            }
            None => cached
                .and_then(|(v, _)| serde_json::from_value::<Vec<ScWikiSearchHit>>(v).ok()),
        }
    }

    /// Fetch a specific SC Wiki resource (`items | vehicles | commodities | blueprints | locations`).
    pub async fn get_resource(&self, kind: &str, slug: &str) -> Option<Value> {
        if !self.enabled {
            return None;
        }
        let k = kind.trim().to_ascii_lowercase();
        if !VALID_KINDS.contains(&k.as_str()) {
            return None;
        }
        let s = slug.trim();
        if s.is_empty() {
            return None;
        }
        let key = format!("{k}:{}", s.to_ascii_lowercase());
        let cached = self.cache_get(&key);
        if let Some((val, false)) = cached.as_ref() {
            return Some(val.clone());
        }

        let url = format!("{}/api/{k}/{}", self.base, urlenc(s));
        match self.fetch_json(&url).await {
            Some(data) => {
                let payload = data.get("data").cloned().unwrap_or(data);
                if payload.is_object() {
                    self.cache_set(&key, payload.clone());
                    Some(payload)
                } else {
                    cached.map(|(v, _)| v)
                }
            }
            None => cached.map(|(v, _)| v),
        }
    }

    /// Fetch the default Star Citizen game version reported by the wiki API.
    pub async fn get_game_version(&self) -> Option<String> {
        if !self.enabled {
            return None;
        }
        let key = "game-version";
        let cached = self.cache_get(key);
        if let Some((val, false)) = cached.as_ref()
            && let Some(code) = val.get("code").and_then(|v| v.as_str())
        {
            return Some(code.to_string());
        }

        let url = format!("{}/api/game-versions/default", self.base);
        match self.fetch_json(&url).await {
            Some(data) => {
                let code = data
                    .pointer("/data/code")
                    .and_then(|v| v.as_str())
                    .map(str::to_string)?;
                self.cache_set(key, serde_json::json!({ "code": code }));
                Some(code)
            }
            None => cached.and_then(|(v, _)| {
                v.get("code").and_then(|c| c.as_str()).map(str::to_string)
            }),
        }
    }

    /// Best-effort enrichment snippet: search + fetch detail for the best match.
    pub async fn enrich(&self, name: &str) -> Option<String> {
        let hits = self.search(name).await?;
        let hit = pick_best_hit(name, &hits)?;
        let kind = type_from_api_url(hit.api_url.as_deref())
            .or_else(|| hit.kind.as_deref().map(|s| s.to_ascii_lowercase()))
            .unwrap_or_else(|| "items".into());
        let slug = slug_from_api_url(hit.api_url.as_deref())
            .or_else(|| hit.slug.clone())
            .unwrap_or_else(|| {
                name.trim()
                    .to_ascii_lowercase()
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join("-")
            });
        let detail = self.get_resource(&kind, &slug).await;
        Some(format_wiki_snippet(hit, detail.as_ref()))
    }

    /// Sync cache-only enrichment lookup (zero network — safe for `!ask` grounding).
    pub fn read_cached_enrichment(&self, name: &str) -> Option<String> {
        let q = name.trim().to_ascii_lowercase();
        if q.is_empty() {
            return None;
        }
        let (val, _) = self.cache_get(&format!("search:{q}"))?;
        let hits: Vec<ScWikiSearchHit> = serde_json::from_value(val).ok()?;
        let hit = pick_best_hit(name, &hits)?;
        let kind = type_from_api_url(hit.api_url.as_deref())
            .or_else(|| hit.kind.as_deref().map(|s| s.to_ascii_lowercase()))
            .unwrap_or_else(|| "items".into());
        let slug = slug_from_api_url(hit.api_url.as_deref()).or_else(|| hit.slug.clone());
        let detail = slug
            .as_deref()
            .and_then(|s| self.cache_get(&format!("{kind}:{}", s.to_ascii_lowercase())))
            .map(|(v, _)| v);
        Some(format_wiki_snippet(hit, detail.as_ref()))
    }

    /// Cached vehicle name list merged with the built-in seed catalog for hangar matching.
    pub async fn list_vehicle_names(&self) -> Vec<String> {
        let mut names: Vec<String> = crate::hangar::SEED_SHIP_NAMES
            .iter()
            .map(|s| (*s).to_string())
            .collect();
        if !self.enabled {
            return names;
        }
        let key = "vehicles:list";
        let cached = self.cache_get(key);
        let fetched = if let Some((val, false)) = cached.as_ref() {
            serde_json::from_value::<Vec<String>>(val.clone()).ok()
        } else {
            let url = format!("{}/api/v2/vehicles?limit=250", self.base);
            match self.fetch_json(&url).await {
                Some(data) => {
                    let live: Vec<String> = data
                        .get("data")
                        .and_then(|d| d.as_array())
                        .into_iter()
                        .flatten()
                        .filter_map(|v| v.get("name").and_then(|n| n.as_str()))
                        .map(|s| s.trim().to_string())
                        .filter(|s| !s.is_empty())
                        .collect();
                    if !live.is_empty()
                        && let Ok(val) = serde_json::to_value(&live)
                    {
                        self.cache_set(key, val);
                    }
                    Some(live)
                }
                None => cached.and_then(|(v, _)| serde_json::from_value::<Vec<String>>(v).ok()),
            }
        };
        if let Some(live) = fetched {
            for n in live {
                if !names.iter().any(|existing| existing.eq_ignore_ascii_case(&n)) {
                    names.push(n);
                }
            }
        }
        names
    }

    async fn fetch_json(&self, url: &str) -> Option<Value> {
        let client = reqwest::Client::builder()
            .timeout(self.timeout)
            .user_agent(UA)
            .build()
            .ok()?;
        let res = client
            .get(url)
            .header("Accept", "application/json")
            .send()
            .await
            .ok()?;
        if !res.status().is_success() {
            return None;
        }
        res.json::<Value>().await.ok()
    }

    fn cache_file_path(&self, key: &str) -> Option<PathBuf> {
        let dir = self.cache_dir.as_ref()?;
        let mut h: u128 = 0x6c62_272e_07bb_0142_62b8_2175_6295_c58d;
        for b in key.as_bytes() {
            h ^= u128::from(*b);
            h = h.wrapping_mul(0x0000_0000_0100_0000_0000_0000_0000_013b);
        }
        Some(dir.join(format!("{h:032x}.json")))
    }

    /// Returns `Some((value, is_stale))` if cached in memory or on disk.
    fn cache_get(&self, key: &str) -> Option<(Value, bool)> {
        let now = now_ms();
        {
            let g = self.mem.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(rec) = g.get(key) {
                return Some((rec.data.clone(), !is_fresh(rec, now)));
            }
        }
        let path = self.cache_file_path(key)?;
        let raw = std::fs::read_to_string(path).ok()?;
        let rec: DiskCacheRecord = serde_json::from_str(&raw).ok()?;
        let stale = !is_fresh(&rec, now);
        let data = rec.data.clone();
        self.mem
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(key.to_string(), rec);
        Some((data, stale))
    }

    pub fn cache_set(&self, key: &str, data: Value) {
        let rec = DiskCacheRecord {
            fetched_at_ms: now_ms(),
            ttl_ms: self.ttl_ms,
            data,
        };
        if let Some(path) = self.cache_file_path(key)
            && let Some(parent) = path.parent()
            && std::fs::create_dir_all(parent).is_ok()
            && let Ok(raw) = serde_json::to_string(&rec)
        {
            let tmp = path.with_extension("json.tmp");
            if std::fs::write(&tmp, raw).is_ok() {
                let _ = std::fs::rename(&tmp, &path);
            }
        }
        self.mem
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(key.to_string(), rec);
    }
}

fn is_fresh(rec: &DiskCacheRecord, now: i64) -> bool {
    let age = now.saturating_sub(rec.fetched_at_ms);
    age >= 0 && (age as u64) < rec.ttl_ms
}

fn pick_best_hit<'a>(name: &str, hits: &'a [ScWikiSearchHit]) -> Option<&'a ScWikiSearchHit> {
    if hits.is_empty() {
        return None;
    }
    let needle = name.trim().to_ascii_lowercase();
    hits.iter()
        .find(|h| h.name.to_ascii_lowercase() == needle)
        .or_else(|| {
            hits.iter().find(|h| {
                let low = h.name.to_ascii_lowercase();
                !low.contains("water bottle")
                    && !low.contains("drink")
                    && !low.contains("poster")
            })
        })
        .or_else(|| hits.first())
}

pub fn normalize_search_payload(data: &Value) -> Vec<ScWikiSearchHit> {
    let mut out = Vec::new();
    let Some(groups) = data.get("data").and_then(|v| v.as_array()) else {
        return out;
    };
    for group in groups {
        if let Some(results) = group.get("results").and_then(|v| v.as_array()) {
            let group_type = group.get("type").and_then(|v| v.as_str()).map(str::to_string);
            for r in results {
                push_hit(&mut out, r, group_type.as_deref());
            }
        } else {
            let t = group.get("type").and_then(|v| v.as_str());
            push_hit(&mut out, group, t);
        }
    }
    out
}

fn push_hit(out: &mut Vec<ScWikiSearchHit>, r: &Value, default_type: Option<&str>) {
    let Some(name) = r.get("name").and_then(|v| v.as_str()).map(str::trim) else {
        return;
    };
    if name.is_empty() {
        return;
    }
    out.push(ScWikiSearchHit {
        name: name.to_string(),
        kind: r
            .get("type")
            .and_then(|v| v.as_str())
            .or(default_type)
            .map(str::to_string),
        slug: r.get("slug").and_then(|v| v.as_str()).map(str::to_string),
        class_name: r
            .get("class_name")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        api_url: r
            .get("api_url")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        web_url: r
            .get("web_url")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        classification_label: r
            .get("classification_label")
            .and_then(|v| v.as_str())
            .map(str::to_string),
    });
}

fn type_from_api_url(url: Option<&str>) -> Option<String> {
    let u = url?;
    let lower = u.to_ascii_lowercase();
    for kind in VALID_KINDS {
        let marker = format!("/api/{kind}/");
        if lower.contains(&marker) {
            return Some((*kind).to_string());
        }
    }
    None
}

fn slug_from_api_url(url: Option<&str>) -> Option<String> {
    let u = url?;
    let lower = u.to_ascii_lowercase();
    for kind in VALID_KINDS {
        let marker = format!("/api/{kind}/");
        if let Some(pos) = lower.find(&marker) {
            let tail = &u[pos + marker.len()..];
            let seg = tail.split(['?', '#', '/']).next().unwrap_or("").trim();
            if !seg.is_empty() {
                return Some(seg.to_string());
            }
        }
    }
    None
}

pub fn format_wiki_snippet(hit: &ScWikiSearchHit, detail: Option<&Value>) -> String {
    let mut lines = Vec::new();
    if let Some(ref kind) = hit.kind {
        lines.push(format!("SC Wiki: {} ({kind})", hit.name));
    } else {
        lines.push(format!("SC Wiki: {}", hit.name));
    }
    if let Some(ref cls) = hit.classification_label {
        lines.push(format!("Class: {cls}"));
    }
    if let Some(d) = detail {
        let desc = d
            .get("description")
            .and_then(|v| {
                v.as_str()
                    .or_else(|| v.get("en_EN").and_then(|e| e.as_str()))
            })
            .unwrap_or("");
        let clean: String = desc.split_whitespace().collect::<Vec<_>>().join(" ");
        if !clean.is_empty() {
            lines.push(clean.chars().take(400).collect());
        }
        if let Some(cargo) = d.get("cargo_capacity").and_then(|v| v.as_f64()) {
            if cargo.fract() == 0.0 {
                lines.push(format!("Cargo: {} SCU", cargo as i64));
            } else {
                lines.push(format!("Cargo: {cargo:.1} SCU"));
            }
        }
        if let Some(secs) = d.get("craft_time_seconds").and_then(|v| v.as_f64()) {
            lines.push(format!("Craft time: ~{} min", (secs / 60.0).round() as i64));
        }
        if let Some(output) = d.get("output_name").and_then(|v| v.as_str()) {
            lines.push(format!("Blueprint output: {output}"));
        }
        if let Some(ings) = d.get("ingredients").and_then(|v| v.as_array())
            && !ings.is_empty()
        {
            let bom: Vec<String> = ings
                .iter()
                .take(8)
                .map(|i| {
                    let n = i.get("name").and_then(|v| v.as_str()).unwrap_or("?");
                    if let Some(q) = i.get("quantity_scu").and_then(|v| v.as_f64()) {
                        format!("{n} {q} SCU")
                    } else {
                        n.to_string()
                    }
                })
                .collect();
            lines.push(format!("Ingredients: {}", bom.join("; ")));
        }
    }
    lines.push(SC_WIKI_ATTRIBUTION.to_string());
    lines.join("\n")
}

fn resolve_cache_dir() -> Option<PathBuf> {
    if let Ok(dir) = std::env::var("ECONOMY_CACHE_DIR")
        && !dir.trim().is_empty()
    {
        return Some(PathBuf::from(dir.trim()).join("sc-wiki"));
    }
    if let Ok(dir) = std::env::var("DATA_DIR")
        && !dir.trim().is_empty()
    {
        return Some(PathBuf::from(dir.trim()).join("economy-cache").join("sc-wiki"));
    }
    None
}

fn env_on(keys: &[&str], default_on: bool) -> bool {
    for k in keys {
        if let Ok(v) = std::env::var(k) {
            let t = v.trim().to_ascii_lowercase();
            if t.is_empty() {
                continue;
            }
            return !(t == "0" || t == "false" || t == "off" || t == "no");
        }
    }
    default_on
}

fn env_url(keys: &[&str], fallback: &str) -> String {
    for k in keys {
        if let Ok(v) = std::env::var(k) {
            let t = v.trim().trim_end_matches('/');
            if !t.is_empty() {
                return t.to_string();
            }
        }
    }
    fallback.to_string()
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn urlenc(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char);
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn normalizes_grouped_search_payload_and_formats_snippet() {
        let payload = json!({
            "data": [
                {
                    "type": "vehicles",
                    "results": [
                        {
                            "name": "Prospector",
                            "slug": "prospector",
                            "api_url": "https://api.star-citizen.wiki/api/vehicles/prospector",
                            "classification_label": "Prospecting and Mining"
                        }
                    ]
                }
            ]
        });
        let hits = normalize_search_payload(&payload);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].name, "Prospector");
        assert_eq!(hits[0].kind.as_deref(), Some("vehicles"));

        let detail = json!({
            "description": { "en_EN": "MISC solo mining vessel." },
            "cargo_capacity": 32
        });
        let snippet = format_wiki_snippet(&hits[0], Some(&detail));
        assert!(snippet.contains("SC Wiki: Prospector (vehicles)"));
        assert!(snippet.contains("Cargo: 32 SCU"));
        assert!(snippet.contains("MISC solo mining vessel."));
        assert!(snippet.contains(SC_WIKI_ATTRIBUTION));
    }

    #[test]
    fn disk_cache_roundtrip_serves_sync_enrichment() {
        let tmp = std::env::temp_dir().join(format!("mp-scwiki-test-{}", now_ms()));
        let _ = std::fs::remove_dir_all(&tmp);
        let client = ScWikiClient::with_options(
            true,
            "http://127.0.0.1:1",
            Some(tmp.clone()),
            60_000,
            Duration::from_millis(200),
        );
        client.cache_set(
            "search:polaris",
            json!([{
                "name": "Polaris",
                "type": "vehicles",
                "slug": "polaris",
                "api_url": "https://api.star-citizen.wiki/api/vehicles/polaris",
                "classification_label": "Corvette"
            }]),
        );
        client.cache_set(
            "vehicles:polaris",
            json!({
                "description": "RSI torpedo corvette.",
                "cargo_capacity": 576
            }),
        );

        // New client reading strictly from disk cache (no network).
        let cold = ScWikiClient::with_options(
            true,
            "http://127.0.0.1:1",
            Some(tmp.clone()),
            60_000,
            Duration::from_millis(200),
        );
        let snippet = cold
            .read_cached_enrichment("Polaris")
            .expect("cached enrichment");
        assert!(snippet.contains("Polaris"));
        assert!(snippet.contains("576 SCU"));
        let (files, fresh, stale, _bytes) = cold.cache_stats();
        assert_eq!(files, 2);
        assert_eq!(fresh, 2);
        assert_eq!(stale, 0);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[tokio::test]
    async fn rejects_invalid_kind_and_fails_open_when_offline() {
        let client = ScWikiClient::with_options(
            true,
            "http://127.0.0.1:1",
            None,
            60_000,
            Duration::from_millis(150),
        );
        assert!(client.get_resource("../etc/passwd", "foo").await.is_none());
        assert!(client.search("Carrack").await.is_none());
        let names = client.list_vehicle_names().await;
        assert!(names.iter().any(|n| n == "Prospector"));
    }
}
