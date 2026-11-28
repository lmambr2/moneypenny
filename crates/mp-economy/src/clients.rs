// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Optional HTTP clients for sc-craft, UEX, and sc-trade.
//! Public JSON only — fail-soft, never throw into the command path.

use std::collections::{HashMap, HashSet};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

const UA: &str = "Moneypenny-OrgEconomy/1.0 (+https://github.com; cache-friendly)";
const SC_CRAFT_ATTR: &str =
    "Blueprints via SC Craft Tools (sc-craft.tools) — cached. Fan data, not CIG.";
const UEX_ATTR: &str = "Prices/commodity flags via UEX Corp API (uexcorp.space) — cached.";
const SC_TRADE_ATTR: &str =
    "Trade data via SC Trade Tools (sc-trade.tools) — community reports, cached. Not CIG.";
const UEX_TTL: Duration = Duration::from_secs(3600);
const SCTRADE_CATALOG_TTL: Duration = Duration::from_secs(24 * 3600);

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
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

async fn get_json(url: &str, timeout: Duration, extra: &[(&str, &str)]) -> Option<Value> {
    let client = reqwest::Client::builder()
        .timeout(timeout)
        .user_agent(UA)
        .build()
        .ok()?;
    let mut req = client.get(url).header("Accept", "application/json");
    for (k, v) in extra {
        req = req.header(*k, *v);
    }
    let res = req.send().await.ok()?;
    if !res.status().is_success() {
        return None;
    }
    res.json::<Value>().await.ok()
}

async fn post_json_status(
    url: &str,
    body: &Value,
    timeout: Duration,
    extra: &[(&str, &str)],
) -> Result<Value, String> {
    let client = reqwest::Client::builder()
        .timeout(timeout)
        .user_agent(UA)
        .build()
        .map_err(|e| format!("sc-trade client error: {e}"))?;
    let mut req = client
        .post(url)
        .header("Accept", "application/json")
        .json(body);
    for (k, v) in extra {
        req = req.header(*k, *v);
    }
    let res = req
        .send()
        .await
        .map_err(|e| format!("sc-trade unavailable: {e}"))?;
    let status = res.status();
    if !status.is_success() {
        let code = status.as_u16();
        let detail = res.text().await.unwrap_or_default();
        let snippet: String = detail.chars().take(180).collect();
        return Err(match code {
            403 => format!(
                "sc-trade rejected the API token (403). Check SC_TRADE_API_TOKEN / Patreon licence. {snippet}"
            ),
            429 => "sc-trade rate limited (429). Back off and retry later.".into(),
            400 => format!(
                "sc-trade bad request (400): {}",
                if snippet.is_empty() {
                    "check ship name / parameters"
                } else {
                    snippet.as_str()
                }
            ),
            _ => format!(
                "sc-trade unavailable ({code}): {}",
                if snippet.is_empty() {
                    "upstream error"
                } else {
                    snippet.as_str()
                }
            ),
        });
    }
    res.json::<Value>()
        .await
        .map_err(|e| format!("sc-trade invalid JSON: {e}"))
}

struct Cache<T> {
    at: Instant,
    fetched_at_ms: i64,
    data: T,
}

pub struct ScCraftClient {
    enabled: bool,
    base: String,
}

impl ScCraftClient {
    pub fn from_env() -> Self {
        Self {
            enabled: env_on(&["ECONOMY_SCCRAFT", "SCCRAFT_ENABLED"], true),
            base: env_url(&["SCCRAFT_API_BASE"], "https://sc-craft.tools"),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub async fn search(&self, query: &str, limit: u32) -> Option<Value> {
        if !self.enabled {
            return None;
        }
        let q = query.trim();
        if q.is_empty() {
            return None;
        }
        let lim = limit.clamp(1, 24);
        let url = format!(
            "{}/api/blueprints?search={}&limit={lim}&page=1",
            self.base,
            urlencoding(q)
        );
        let data = get_json(&url, Duration::from_secs(8), &[]).await?;
        let items = data.get("items").cloned().unwrap_or_else(|| json!([]));
        let total = data
            .pointer("/pagination/total")
            .and_then(|v| v.as_u64())
            .unwrap_or_else(|| items.as_array().map(|a| a.len() as u64).unwrap_or(0));
        Some(json!({
            "items": rank_blueprints(q, items),
            "total": total,
            "attribution": SC_CRAFT_ATTR,
        }))
    }

    pub async fn resolve(&self, query: &str, qty: u32) -> Option<Value> {
        let found = self.search(query, 12).await?;
        let items = found.get("items")?.as_array()?;
        let best = items.first()?.clone();
        let mut bp = best.clone();
        if bp
            .get("ingredients")
            .and_then(|i| i.as_array())
            .map(|a| a.is_empty())
            .unwrap_or(true)
            && let Some(id) = bp
                .get("id")
                .and_then(|v| v.as_u64())
                .or_else(|| bp.get("id").and_then(|v| v.as_i64()).map(|n| n as u64))
            {
                let url = format!("{}/api/blueprints/{id}", self.base);
                if let Some(full) = get_json(&url, Duration::from_secs(8), &[]).await
                    && full.get("name").is_some() {
                        bp = full;
                    }
            }
        let n = qty.max(1);
        let bom = blueprint_bom(&bp, n);
        Some(json!({
            "blueprint": {
                "id": bp.get("id"),
                "blueprintId": bp.get("blueprint_id"),
                "name": bp.get("name"),
                "category": bp.get("category"),
                "craftTimeSeconds": bp.get("craft_time_seconds"),
            },
            "qty": n,
            "bom": bom,
            "attribution": SC_CRAFT_ATTR,
        }))
    }
}

fn urlencoding(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

fn norm(s: &str) -> String {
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

fn norm_commodity(s: &str) -> String {
    let lower = s.trim().to_ascii_lowercase();
    let stripped = lower
        .replace("(raw)", "")
        .replace("(ore)", "")
        .replace("(refined)", "");
    stripped
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect()
}

pub fn score_blueprint_match(query: &str, name: &str, id: &str, category: &str) -> i32 {
    let q = norm(query);
    if q.is_empty() {
        return 0;
    }
    let name = norm(name);
    let id = norm(id);
    let cat = norm(category);
    if name == q || id == q {
        return 100;
    }
    if name.starts_with(&q) || id.starts_with(&q) {
        return 80;
    }
    if name.contains(&q) || id.contains(&q) {
        return 60;
    }
    let tokens: Vec<&str> = q.split(' ').collect();
    if tokens.len() > 1 && tokens.iter().all(|t| name.contains(t) || id.contains(t)) {
        return 50;
    }
    if cat.contains(&q) {
        return 20;
    }
    0
}

fn rank_blueprints(query: &str, items: Value) -> Value {
    let mut rows: Vec<Value> = items.as_array().cloned().unwrap_or_default();
    rows.sort_by(|a, b| {
        let sa = score_blueprint_match(
            query,
            a.get("name").and_then(|v| v.as_str()).unwrap_or(""),
            a.get("blueprint_id").and_then(|v| v.as_str()).unwrap_or(""),
            a.get("category").and_then(|v| v.as_str()).unwrap_or(""),
        );
        let sb = score_blueprint_match(
            query,
            b.get("name").and_then(|v| v.as_str()).unwrap_or(""),
            b.get("blueprint_id").and_then(|v| v.as_str()).unwrap_or(""),
            b.get("category").and_then(|v| v.as_str()).unwrap_or(""),
        );
        sb.cmp(&sa)
    });
    json!(rows)
}

fn blueprint_bom(bp: &Value, qty: u32) -> Vec<Value> {
    let n = qty.max(1) as f64;
    let mut out = Vec::new();
    let Some(ings) = bp.get("ingredients").and_then(|v| v.as_array()) else {
        return out;
    };
    for ing in ings {
        let opt = ing
            .get("options")
            .and_then(|v| v.as_array())
            .and_then(|a| a.first());
        let name = ing
            .get("name")
            .and_then(|v| v.as_str())
            .or_else(|| opt.and_then(|o| o.get("name").and_then(|v| v.as_str())))
            .or_else(|| ing.get("slot").and_then(|v| v.as_str()))
            .unwrap_or("unknown")
            .trim();
        let scu = ing
            .get("quantity_scu")
            .and_then(|v| v.as_f64())
            .or_else(|| opt.and_then(|o| o.get("quantity_scu").and_then(|v| v.as_f64())))
            .unwrap_or(0.0);
        if !scu.is_finite() || scu <= 0.0 {
            continue;
        }
        let amount = (scu * n * 1000.0).round() / 1000.0;
        let material_id = name
            .to_ascii_lowercase()
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '-' })
            .collect::<String>()
            .trim_matches('-')
            .to_string();
        out.push(json!({
            "material": name,
            "materialId": if material_id.is_empty() { "material" } else { &material_id },
            "amount": amount,
            "unit": "SCU",
            "unstable": false,
        }));
    }
    out
}

pub struct UexClient {
    enabled: bool,
    base: String,
    api_key: String,
    fetch_supply: bool,
    cache: Mutex<Option<Cache<Vec<Value>>>>,
    terminal_cache: Mutex<HashMap<u64, Cache<Vec<Value>>>>,
}

impl UexClient {
    pub fn from_env() -> Self {
        Self {
            enabled: env_on(&["ECONOMY_UEX", "UEX_ENABLED"], true),
            base: env_url(&["UEX_API_BASE"], "https://api.uexcorp.space"),
            api_key: std::env::var("UEX_API_KEY")
                .unwrap_or_default()
                .trim()
                .to_string(),
            fetch_supply: true,
            cache: Mutex::new(None),
            terminal_cache: Mutex::new(HashMap::new()),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub fn clear_cache(&self) {
        *self.cache.lock().expect("uex") = None;
        self.terminal_cache.lock().expect("uex term").clear();
    }

    pub fn cache_stats(&self) -> (usize, usize, usize, usize) {
        let mut files = 0usize;
        let mut fresh = 0usize;
        let mut stale = 0usize;
        let mut bytes = 0usize;
        if let Some(c) = self.cache.lock().expect("uex").as_ref() {
            files += 1;
            if c.at.elapsed() < UEX_TTL {
                fresh += 1;
            } else {
                stale += 1;
            }
            bytes += c.data.len() * 128;
        }
        let terms = self.terminal_cache.lock().expect("uex term");
        for c in terms.values() {
            files += 1;
            if c.at.elapsed() < UEX_TTL {
                fresh += 1;
            } else {
                stale += 1;
            }
            bytes += c.data.len() * 96;
        }
        (files, fresh, stale, bytes)
    }

    async fn get_uex_json(&self, url: &str) -> Option<Value> {
        if self.api_key.is_empty() {
            get_json(url, Duration::from_secs(8), &[]).await
        } else {
            let bearer = format!("Bearer {}", self.api_key);
            let extra = [
                ("Authorization", bearer.as_str()),
                ("Authorization-Api", self.api_key.as_str()),
            ];
            get_json(url, Duration::from_secs(8), &extra).await
        }
    }

    async fn commodities_raw(&self, force: bool) -> Option<(Vec<Value>, i64)> {
        if !self.enabled {
            return None;
        }
        if !force {
            let g = self.cache.lock().expect("uex");
            if let Some(c) = g.as_ref()
                && c.at.elapsed() < UEX_TTL {
                    return Some((c.data.clone(), c.fetched_at_ms));
                }
        }
        let url = format!("{}/2.0/commodities", self.base);
        let data = self.get_uex_json(&url).await?;
        let list = data
            .get("data")
            .and_then(|v| v.as_array())
            .cloned()
            .or_else(|| data.as_array().cloned())
            .unwrap_or_default();
        let fetched_at_ms = now_ms();
        *self.cache.lock().expect("uex") = Some(Cache {
            at: Instant::now(),
            fetched_at_ms,
            data: list.clone(),
        });
        Some((list, fetched_at_ms))
    }

    pub async fn refresh_commodities(&self) -> Result<usize, String> {
        if !self.enabled {
            return Err("UEX disabled (ECONOMY_UEX=0)".into());
        }
        match self.commodities_raw(true).await {
            Some((list, _)) => Ok(list.len()),
            None => Err("UEX commodities fetch failed".into()),
        }
    }

    async fn terminal_prices(&self, commodity_id: u64) -> Vec<Value> {
        if !self.enabled || !self.fetch_supply || commodity_id == 0 {
            return Vec::new();
        }
        {
            let g = self.terminal_cache.lock().expect("uex term");
            if let Some(c) = g.get(&commodity_id)
                && c.at.elapsed() < UEX_TTL {
                    return c.data.clone();
                }
        }
        let url = format!(
            "{}/2.0/commodities_prices?id_commodity={commodity_id}",
            self.base
        );
        let Some(data) = self.get_uex_json(&url).await else {
            return Vec::new();
        };
        let list = data
            .get("data")
            .and_then(|v| v.as_array())
            .cloned()
            .or_else(|| data.as_array().cloned())
            .unwrap_or_default();
        self.terminal_cache.lock().expect("uex term").insert(
            commodity_id,
            Cache {
                at: Instant::now(),
                fetched_at_ms: now_ms(),
                data: list.clone(),
            },
        );
        list
    }

    pub async fn commodities_list(&self) -> Option<Value> {
        let (list, _) = self.commodities_raw(false).await?;
        let mut commodities: Vec<Value> = list
            .into_iter()
            .filter_map(|c| {
                let name = c.get("name")?.as_str()?.to_string();
                if name.is_empty() {
                    return None;
                }
                let sell = c
                    .get("price_sell")
                    .and_then(|v| v.as_f64())
                    .filter(|n| *n > 0.0);
                let buy = c
                    .get("price_buy")
                    .and_then(|v| v.as_f64())
                    .filter(|n| *n > 0.0);
                Some(json!({
                    "id": c.get("id"),
                    "name": name,
                    "code": c.get("code").and_then(|v| v.as_str()).unwrap_or(""),
                    "sell": sell,
                    "buy": buy,
                    "isRaw": c.get("is_raw").and_then(|v| v.as_u64()).unwrap_or(0) != 0,
                }))
            })
            .collect();
        commodities.sort_by(|a, b| {
            a["name"]
                .as_str()
                .unwrap_or("")
                .to_ascii_lowercase()
                .cmp(&b["name"].as_str().unwrap_or("").to_ascii_lowercase())
        });
        let count = commodities.len();
        Some(json!({
            "commodities": commodities,
            "count": count,
            "attribution": UEX_ATTR,
        }))
    }

    pub async fn lookup_price(&self, query: &str) -> Option<Value> {
        let (list, fetched_at_ms) = self.commodities_raw(false).await?;
        let q = norm_commodity(query);
        if q.is_empty() {
            return None;
        }
        let matches: Vec<&Value> = list
            .iter()
            .filter(|c| {
                let n = norm_commodity(c.get("name").and_then(|v| v.as_str()).unwrap_or(""));
                let code = c
                    .get("code")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                n == q || (!n.is_empty() && (n.contains(&q) || q.contains(&n))) || code == q
            })
            .collect();
        if matches.is_empty() {
            return None;
        }
        let refined: Vec<&Value> = matches
            .iter()
            .copied()
            .filter(|m| m.get("is_raw").and_then(|v| v.as_u64()).unwrap_or(0) == 0)
            .collect();
        let pool = if refined.is_empty() {
            &matches
        } else {
            &refined
        };
        let sell = pool
            .iter()
            .filter_map(|c| {
                c.get("price_sell")
                    .and_then(|v| v.as_f64())
                    .filter(|n| *n > 0.0)
            })
            .fold(None, |acc: Option<f64>, n| {
                Some(acc.map(|a| a.max(n)).unwrap_or(n))
            });
        let buy = pool
            .iter()
            .filter_map(|c| {
                c.get("price_buy")
                    .and_then(|v| v.as_f64())
                    .filter(|n| *n > 0.0)
            })
            .fold(None, |acc: Option<f64>, n| {
                Some(acc.map(|a| a.min(n)).unwrap_or(n))
            });
        let primary = sell
            .and_then(|s| {
                pool.iter()
                    .copied()
                    .find(|m| m.get("price_sell").and_then(|v| v.as_f64()) == Some(s))
            })
            .unwrap_or(pool[0]);

        let primary_id = primary.get("id").and_then(|v| v.as_u64()).unwrap_or(0);
        let supply = if primary_id > 0 {
            let rows = self.terminal_prices(primary_id).await;
            if rows.is_empty() {
                Value::Null
            } else {
                build_supply_hint(&rows)
            }
        } else {
            Value::Null
        };

        let format_match = |m: &Value| {
            let m_sell = m
                .get("price_sell")
                .and_then(|v| v.as_f64())
                .filter(|n| *n > 0.0);
            let m_buy = m
                .get("price_buy")
                .and_then(|v| v.as_f64())
                .filter(|n| *n > 0.0);
            json!({
                "id": m.get("id"),
                "name": m.get("name"),
                "code": m.get("code").and_then(|v| v.as_str()).unwrap_or(""),
                "sell": m_sell,
                "buy": m_buy,
                "isRaw": m.get("is_raw").and_then(|v| v.as_u64()).unwrap_or(0) != 0,
            })
        };

        Some(json!({
            "commodity": format_match(primary),
            "source": "uex",
            "sell": sell,
            "buy": buy,
            "fetchedAt": fetched_at_ms,
            "matchCount": matches.len(),
            "matches": matches.iter().take(8).map(|m| format_match(m)).collect::<Vec<_>>(),
            "supply": supply,
            "attribution": UEX_ATTR,
        }))
    }
}

pub fn build_supply_hint(rows: &[Value]) -> Value {
    let mut sell_offers: Vec<(f64, Value)> = Vec::new();
    let mut buy_offers: Vec<(f64, Value)> = Vec::new();
    let mut ratios: Vec<f64> = Vec::new();

    for r in rows {
        let term = r
            .get("terminal_name")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| {
                let id = r
                    .get("id_terminal")
                    .and_then(|v| v.as_u64())
                    .map(|n| n.to_string())
                    .unwrap_or_else(|| "?".into());
                format!("terminal#{id}")
            });
        let sell = r.get("price_sell").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let buy = r.get("price_buy").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let stock = r
            .get("scu_sell_stock")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        let stock_avg = r
            .get("scu_sell_stock_avg")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        if sell > 0.0 {
            let mut row = json!({ "name": term, "price": sell });
            if stock > 0.0 {
                row["stock"] = json!(stock);
            }
            if stock_avg > 0.0 {
                row["stockAvg"] = json!(stock_avg);
            }
            sell_offers.push((sell, row));
            if stock > 0.0 && stock_avg > 0.0 {
                ratios.push((stock / stock_avg) * 100.0);
            }
        }
        if buy > 0.0 {
            buy_offers.push((buy, json!({ "name": term, "price": buy })));
        }
    }

    sell_offers.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    buy_offers.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

    let supply_pct = if ratios.is_empty() {
        None
    } else {
        ratios.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        let mid = ratios.len() / 2;
        let median = if ratios.len().is_multiple_of(2) {
            (ratios[mid - 1] + ratios[mid]) / 2.0
        } else {
            ratios[mid]
        };
        Some((median * 10.0).round() / 10.0)
    };

    json!({
        "supplyPct": supply_pct,
        "sellTerminals": sell_offers.into_iter().take(8).map(|(_, v)| v).collect::<Vec<_>>(),
        "buyTerminals": buy_offers.into_iter().take(8).map(|(_, v)| v).collect::<Vec<_>>(),
        "sampleSize": rows.len(),
    })
}

fn clamp_box(n: Option<u64>, fallback: u64) -> u64 {
    const ALLOWED: [u64; 7] = [1, 2, 4, 8, 16, 24, 32];
    let v = n.unwrap_or(fallback);
    if ALLOWED.contains(&v) {
        return v;
    }
    let mut best = 1u64;
    for a in ALLOWED {
        if a <= v {
            best = a;
        }
    }
    best
}

fn extract_str_list(v: &Value, keys: &[&str]) -> Vec<String> {
    for k in keys {
        if let Some(val) = v.get(*k) {
            if let Some(arr) = val.as_array() {
                let items: Vec<String> = arr
                    .iter()
                    .filter_map(|x| x.as_str().map(str::trim).filter(|s| !s.is_empty()))
                    .map(str::to_string)
                    .collect();
                if !items.is_empty() {
                    return items;
                }
            } else if let Some(s) = val.as_str() {
                let items: Vec<String> = s
                    .split(',')
                    .map(str::trim)
                    .filter(|p| !p.is_empty())
                    .map(str::to_string)
                    .collect();
                if !items.is_empty() {
                    return items;
                }
            }
        }
    }
    Vec::new()
}

/// Build an sc-trade.tools `BoundedTradeFormDto` from either Vue/chat shorthand
/// (`ship`, `invest`, `stops`, `profit`, `loc`) or raw DTO keys.
pub fn build_trades_body(raw: &Value, expanded_locations: Vec<String>) -> Value {
    let location_names = if !expanded_locations.is_empty() {
        expanded_locations
    } else {
        extract_str_list(raw, &["locationNames", "locationInclude", "loc"])
    };
    let commodity_names = extract_str_list(raw, &["commodityNames", "commodityInclude"]);
    let ship = raw
        .get("ship")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("Freelancer");
    let investment = raw
        .get("investment")
        .or_else(|| raw.get("invest"))
        .and_then(|v| v.as_u64().or_else(|| v.as_f64().map(|n| n.max(0.0) as u64)))
        .unwrap_or(100_000)
        .clamp(1, 100_000_000);
    let max_stops = raw
        .get("maxStops")
        .or_else(|| raw.get("stops"))
        .and_then(|v| v.as_u64())
        .unwrap_or(1)
        .clamp(1, 5);
    let min_inv = raw
        .get("minInventorySizeInScu")
        .and_then(|v| v.as_u64())
        .unwrap_or(1);
    let min_sec = raw
        .get("minSecurityLevel")
        .and_then(|v| v.as_u64())
        .unwrap_or(1)
        .min(99);
    let profit_type = match raw
        .get("profitType")
        .or_else(|| raw.get("profit"))
        .and_then(|v| v.as_str())
    {
        Some("pure") => "pure",
        _ => "time",
    };
    let box_size = clamp_box(
        raw.get("supportedBoxSizeInScu").and_then(|v| v.as_u64()),
        32,
    );
    let use_auto_loading = raw
        .get("useAutoLoading")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let allow_wait_times = raw
        .get("allowWaitTimes")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let avoid_hidden = raw
        .get("avoidHiddenLocations")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let smart_filters = raw
        .get("smartFilters")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let mut body = json!({
        "locationNames": location_names,
        "locationNamesType": if location_names.is_empty() { "blacklist" } else { "whitelist" },
        "locationTypes": [],
        "locationTypesType": "blacklist",
        "factionNames": [],
        "factionsNamesType": "blacklist",
        "commodityNames": commodity_names,
        "commodityNamesType": if commodity_names.is_empty() { "blacklist" } else { "whitelist" },
        "commodityTypes": [],
        "commodityTypesType": "blacklist",
        "ship": ship,
        "investment": investment,
        "maxStops": max_stops,
        "maxVolume": 1,
        "minInventorySizeInScu": min_inv,
        "minSecurityLevel": min_sec,
        "profitType": profit_type,
        "supportedBoxSizeInScu": box_size,
        "useAutoLoading": use_auto_loading,
        "allowWaitTimes": allow_wait_times,
        "avoidHiddenLocations": avoid_hidden,
        "smartFilters": smart_filters,
    });
    if let Some(origin) = raw
        .get("originShop")
        .or_else(|| raw.get("origin"))
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        body["origin"] = json!(origin);
    }
    body
}

pub fn build_itinerary_body(
    raw: &Value,
    origin: &str,
    destination: &str,
    expanded_locations: Vec<String>,
) -> Value {
    let mut body = build_trades_body(raw, expanded_locations);
    let detour = raw
        .get("allowableDetour")
        .or_else(|| raw.get("detour"))
        .and_then(|v| v.as_u64())
        .unwrap_or(25)
        .min(100);
    body["origin"] = json!(origin);
    body["destination"] = json!(destination);
    body["allowableDetour"] = json!(detour);
    body
}

pub fn build_buyers_body(
    raw: &Value,
    commodity: &str,
    scu: u32,
    expanded_locations: Vec<String>,
) -> Value {
    let location_names = if !expanded_locations.is_empty() {
        expanded_locations
    } else {
        extract_str_list(raw, &["locationNames", "locationInclude", "loc"])
    };
    let min_inv = raw
        .get("minInventorySizeInScu")
        .and_then(|v| v.as_u64())
        .unwrap_or(1);
    let min_sec = raw
        .get("minSecurityLevel")
        .and_then(|v| v.as_u64())
        .unwrap_or(1)
        .min(99);
    let box_size = clamp_box(
        raw.get("supportedBoxSizeInScu").and_then(|v| v.as_u64()),
        32,
    );
    let is_stolen = raw
        .get("isCargoStolen")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let allow_wait = raw
        .get("allowWaitTimes")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let avoid_hidden = raw
        .get("avoidHiddenLocations")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);

    json!({
        "locationNames": location_names,
        "locationNamesType": if location_names.is_empty() { "blacklist" } else { "whitelist" },
        "locationTypes": [],
        "locationTypesType": "blacklist",
        "factionNames": [],
        "factionsNamesType": "blacklist",
        "commodityName": commodity,
        "commodityQuantityInScu": scu.max(1),
        "isCargoStolen": is_stolen,
        "minInventorySizeInScu": min_inv,
        "minSecurityLevel": min_sec,
        "supportedBoxSizeInScu": box_size,
        "allowWaitTimes": allow_wait,
        "avoidHiddenLocations": avoid_hidden,
    })
}

pub struct ScTradeClient {
    enabled: bool,
    base: String,
    token: String,
    ships_cache: Mutex<Option<Cache<Vec<Value>>>>,
    locations_cache: Mutex<Option<Cache<Vec<String>>>>,
}

impl ScTradeClient {
    pub fn from_env() -> Self {
        Self {
            enabled: env_on(&["ECONOMY_SCTRADE", "SCTRADE_ENABLED"], true),
            base: env_url(&["SCTRADE_API_BASE"], "https://sc-trade.tools"),
            token: std::env::var("SC_TRADE_API_TOKEN")
                .or_else(|_| std::env::var("SCTRADE_API_TOKEN"))
                .or_else(|_| std::env::var("ECONOMY_SCTRADE_TOKEN"))
                .unwrap_or_default()
                .trim()
                .to_string(),
            ships_cache: Mutex::new(None),
            locations_cache: Mutex::new(None),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub fn has_token(&self) -> bool {
        !self.token.is_empty()
    }

    pub fn clear_cache(&self) {
        *self.ships_cache.lock().expect("sct ships") = None;
        *self.locations_cache.lock().expect("sct locs") = None;
    }

    pub fn cache_stats(&self) -> (usize, usize, usize, usize) {
        let mut files = 0usize;
        let mut fresh = 0usize;
        let mut stale = 0usize;
        let mut bytes = 0usize;
        if let Some(c) = self.ships_cache.lock().expect("sct ships").as_ref() {
            files += 1;
            if c.at.elapsed() < SCTRADE_CATALOG_TTL {
                fresh += 1;
            } else {
                stale += 1;
            }
            bytes += c.data.len() * 64;
        }
        if let Some(c) = self.locations_cache.lock().expect("sct locs").as_ref() {
            files += 1;
            if c.at.elapsed() < SCTRADE_CATALOG_TTL {
                fresh += 1;
            } else {
                stale += 1;
            }
            bytes += c.data.len() * 48;
        }
        (files, fresh, stale, bytes)
    }

    async fn ships_raw(&self, force: bool) -> Option<Vec<Value>> {
        if !self.enabled {
            return None;
        }
        if !force {
            let g = self.ships_cache.lock().expect("sct ships");
            if let Some(c) = g.as_ref()
                && c.at.elapsed() < SCTRADE_CATALOG_TTL {
                    return Some(c.data.clone());
                }
        }
        let url = format!("{}/api/ships", self.base);
        let data = get_json(&url, Duration::from_secs(12), &[]).await?;
        let arr = if data.is_array() {
            data.as_array()?.clone()
        } else {
            data.get("ships")?.as_array()?.clone()
        };
        *self.ships_cache.lock().expect("sct ships") = Some(Cache {
            at: Instant::now(),
            fetched_at_ms: now_ms(),
            data: arr.clone(),
        });
        Some(arr)
    }

    pub async fn refresh_ships(&self) -> Result<usize, String> {
        if !self.enabled {
            return Err("sc-trade disabled (ECONOMY_SCTRADE=0)".into());
        }
        match self.ships_raw(true).await {
            Some(list) => Ok(list.len()),
            None => Err("sc-trade ships fetch failed".into()),
        }
    }

    pub async fn ships(&self, q: &str) -> Option<Value> {
        let arr = self.ships_raw(false).await?;
        Some(format_ships_list(arr, q))
    }

    async fn locations_raw(&self) -> Vec<String> {
        if !self.enabled {
            return Vec::new();
        }
        {
            let g = self.locations_cache.lock().expect("sct locs");
            if let Some(c) = g.as_ref()
                && c.at.elapsed() < SCTRADE_CATALOG_TTL {
                    return c.data.clone();
                }
        }
        let url = format!("{}/api/locations", self.base);
        let Some(data) = get_json(&url, Duration::from_secs(12), &[]).await else {
            return Vec::new();
        };
        let names: Vec<String> = data
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| v.get("name").and_then(|n| n.as_str()).map(str::to_string))
            .collect();
        *self.locations_cache.lock().expect("sct locs") = Some(Cache {
            at: Instant::now(),
            fetched_at_ms: now_ms(),
            data: names.clone(),
        });
        names
    }

    async fn expand_locations(&self, raw: &Value) -> Vec<String> {
        let explicit = extract_str_list(raw, &["locationNames"]);
        if !explicit.is_empty() {
            return explicit;
        }
        let prefixes = extract_str_list(raw, &["locationInclude", "loc"]);
        if prefixes.is_empty() {
            return Vec::new();
        }
        let locs = self.locations_raw().await;
        if locs.is_empty() {
            return prefixes;
        }
        let mut out = HashSet::new();
        for p in &prefixes {
            let pl = p.to_ascii_lowercase();
            let mut hit = false;
            for loc in &locs {
                let ll = loc.to_ascii_lowercase();
                if ll.starts_with(&pl) || ll.contains(&pl) {
                    out.insert(loc.clone());
                    hit = true;
                }
            }
            if !hit {
                out.insert(p.clone());
            }
        }
        let mut list: Vec<String> = out.into_iter().collect();
        list.sort();
        list.truncate(200);
        list
    }

    fn require_token(&self) -> Result<(), String> {
        if !self.enabled {
            return Err("sc-trade disabled (ECONOMY_SCTRADE=0).".into());
        }
        if !self.has_token() {
            return Err(
                "SC Trade API token required for route tools. Set SC_TRADE_API_TOKEN (Patreon API licence)."
                    .into(),
            );
        }
        Ok(())
    }

    pub async fn find_trades(&self, raw: &Value) -> Result<Value, String> {
        self.require_token()?;
        let locs = self.expand_locations(raw).await;
        let dto = build_trades_body(raw, locs);
        let url = format!("{}/api/tools/trades", self.base);
        let extra = [("token", self.token.as_str())];
        let data = post_json_status(&url, &dto, Duration::from_secs(45), &extra).await?;
        let max = raw
            .get("maxResults")
            .and_then(|v| v.as_u64())
            .unwrap_or(5)
            .clamp(1, 15) as usize;
        let mut routes = if let Some(arr) = data.as_array() {
            arr.clone()
        } else {
            data.get("routes")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default()
        };
        routes.truncate(max);
        Ok(json!({
            "routes": routes,
            "attribution": SC_TRADE_ATTR,
        }))
    }

    pub async fn find_buyers(
        &self,
        raw: &Value,
        commodity: &str,
        scu: u32,
    ) -> Result<Value, String> {
        self.require_token()?;
        let locs = self.expand_locations(raw).await;
        let dto = build_buyers_body(raw, commodity, scu, locs);
        let url = format!("{}/api/tools/buyers", self.base);
        let extra = [("token", self.token.as_str())];
        let data = post_json_status(&url, &dto, Duration::from_secs(45), &extra).await?;
        let max = raw
            .get("maxResults")
            .and_then(|v| v.as_u64())
            .unwrap_or(8)
            .clamp(1, 15) as usize;
        let mut buyers = if let Some(arr) = data.as_array() {
            arr.clone()
        } else {
            data.get("buyers")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default()
        };
        buyers.truncate(max);
        Ok(json!({
            "commodity": commodity,
            "scu": scu,
            "buyers": buyers,
            "attribution": SC_TRADE_ATTR,
        }))
    }

    pub async fn find_itinerary(
        &self,
        raw: &Value,
        origin: &str,
        destination: &str,
    ) -> Result<Value, String> {
        self.require_token()?;
        let locs = self.expand_locations(raw).await;
        let dto = build_itinerary_body(raw, origin, destination, locs);
        let url = format!("{}/api/tools/itinerary", self.base);
        let extra = [("token", self.token.as_str())];
        let data = post_json_status(&url, &dto, Duration::from_secs(45), &extra).await?;
        let max = raw
            .get("maxResults")
            .and_then(|v| v.as_u64())
            .unwrap_or(5)
            .clamp(1, 15) as usize;
        let mut routes = if let Some(arr) = data.as_array() {
            arr.clone()
        } else {
            data.get("routes")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default()
        };
        routes.truncate(max);
        Ok(json!({
            "routes": routes,
            "attribution": SC_TRADE_ATTR,
        }))
    }

    pub async fn find_circuit(&self, trade_id: i64, raw: &Value) -> Result<Value, String> {
        self.require_token()?;
        let locs = self.expand_locations(raw).await;
        let dto = build_trades_body(raw, locs);
        let url = format!("{}/api/tools/circuits/{trade_id}", self.base);
        let extra = [("token", self.token.as_str())];
        let data = post_json_status(&url, &dto, Duration::from_secs(45), &extra).await?;
        let max = raw
            .get("maxResults")
            .and_then(|v| v.as_u64())
            .unwrap_or(5)
            .clamp(1, 15) as usize;
        let mut routes = if let Some(arr) = data.as_array() {
            arr.clone()
        } else {
            data.get("routes")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default()
        };
        routes.truncate(max);
        Ok(json!({
            "routes": routes,
            "attribution": SC_TRADE_ATTR,
        }))
    }
}

fn format_ships_list(arr: Vec<Value>, q: &str) -> Value {
    let q = q.trim().to_ascii_lowercase();
    let mut ships: Vec<Value> = arr
        .into_iter()
        .filter(|s| {
            if q.is_empty() {
                return true;
            }
            s.get("name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_lowercase()
                .contains(&q)
        })
        .map(|s| {
            json!({
                "name": s.get("name"),
                "maxBoxSizeInScu": s.get("maxBoxSizeInScu").or_else(|| s.get("max_box_size_in_scu")),
            })
        })
        .collect();
    let total = ships.len();
    ships.truncate(100);
    json!({
        "ships": ships,
        "total": total,
        "attribution": SC_TRADE_ATTR,
    })
}

pub struct EconomyClients {
    pub sc_craft: ScCraftClient,
    pub uex: UexClient,
    pub sc_trade: ScTradeClient,
    pub sc_wiki: crate::sc_wiki::ScWikiClient,
}

impl EconomyClients {
    pub fn from_env() -> Self {
        Self {
            sc_craft: ScCraftClient::from_env(),
            uex: UexClient::from_env(),
            sc_trade: ScTradeClient::from_env(),
            sc_wiki: crate::sc_wiki::ScWikiClient::from_env(),
        }
    }

    pub fn overview_flags(&self) -> Value {
        json!({
            "scCraft": self.sc_craft.is_enabled(),
            "scTrade": self.sc_trade.is_enabled(),
            "scTradeToken": self.sc_trade.has_token(),
            "scWiki": self.sc_wiki.is_enabled(),
            "uex": self.uex.is_enabled(),
        })
    }

    /// Cache statistics in the array-of-sources shape expected by Economy.vue.
    pub fn cache_stats(&self) -> Value {
        let (u_files, u_fresh, u_stale, u_bytes) = self.uex.cache_stats();
        let (t_files, t_fresh, t_stale, t_bytes) = self.sc_trade.cache_stats();
        let (w_files, w_fresh, w_stale, w_bytes) = self.sc_wiki.cache_stats();
        let seed_bytes = crate::catalog::ORES.len() * 256;
        let total_files = 1 + u_files + t_files + w_files;
        let total_bytes = seed_bytes + u_bytes + t_bytes + w_bytes;
        json!({
            "rootLabel": "in-memory + disk + sqlite",
            "backend": "sqlite",
            "totalFiles": total_files,
            "totalBytes": total_bytes,
            "sources": [
                { "source": "seed", "files": 1, "fresh": 1, "stale": 0 },
                { "source": "uex", "files": u_files, "fresh": u_fresh, "stale": u_stale },
                { "source": "sc-trade", "files": t_files, "fresh": t_fresh, "stale": t_stale },
                { "source": "sc-wiki", "files": w_files, "fresh": w_fresh, "stale": w_stale },
            ],
        })
    }
}

static CLIENTS: OnceLock<EconomyClients> = OnceLock::new();

pub fn clients() -> &'static EconomyClients {
    CLIENTS.get_or_init(EconomyClients::from_env)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn lookup_price_uses_cached_fetch_time_and_full_match_fields() {
        let mut client = UexClient::from_env();
        client.enabled = true;
        client.fetch_supply = false;
        *client.cache.lock().expect("uex") = Some(Cache {
            at: Instant::now(),
            fetched_at_ms: 1_500,
            data: vec![
                json!({
                    "id": 1,
                    "name": "Agricium",
                    "code": "AGR",
                    "price_sell": 9.0,
                    "price_buy": 4.0,
                    "is_raw": 0
                }),
                json!({
                    "id": 2,
                    "name": "Agricium (Raw)",
                    "code": "AGRR",
                    "price_sell": 3.0,
                    "price_buy": 0.0,
                    "is_raw": 1
                }),
            ],
        });
        let v = client.lookup_price("Agricium").await.expect("price");
        assert_eq!(v["fetchedAt"], 1_500);
        assert_eq!(v["source"], "uex");
        assert_eq!(v["sell"], 9.0);
        assert_eq!(v["matches"].as_array().unwrap().len(), 2);
        assert_eq!(v["matches"][0]["sell"], 9.0);
        assert_eq!(v["matches"][0]["isRaw"], false);
        assert_eq!(v["matches"][1]["isRaw"], true);
    }

    #[test]
    fn supply_hint_computes_median_and_sorts_terminals() {
        let rows = vec![
            json!({"terminal_name": "Lorville", "price_sell": 100.0, "scu_sell_stock": 50.0, "scu_sell_stock_avg": 100.0}),
            json!({"terminal_name": "Area18", "price_sell": 140.0, "scu_sell_stock": 80.0, "scu_sell_stock_avg": 100.0}),
            json!({"terminal_name": "Orison", "price_sell": 120.0, "scu_sell_stock": 100.0, "scu_sell_stock_avg": 100.0}),
        ];
        let hint = build_supply_hint(&rows);
        assert_eq!(hint["sampleSize"], 3);
        assert_eq!(hint["supplyPct"], 80.0);
        assert_eq!(hint["sellTerminals"][0]["name"], "Area18");
        assert_eq!(hint["sellTerminals"][0]["price"], 140.0);
    }

    #[test]
    fn sc_trade_dto_builders_translate_vue_shorthand() {
        let trades = build_trades_body(
            &json!({"ship": "C2 Hercules", "invest": 250000, "stops": 3, "profit": "pure"}),
            vec!["Stanton > Crusader".into()],
        );
        assert_eq!(trades["ship"], "C2 Hercules");
        assert_eq!(trades["investment"], 250000);
        assert_eq!(trades["maxStops"], 3);
        assert_eq!(trades["profitType"], "pure");
        assert_eq!(trades["locationNamesType"], "whitelist");
        assert_eq!(trades["locationNames"][0], "Stanton > Crusader");

        let buyers = build_buyers_body(&json!({}), "Agricium", 32, vec![]);
        assert_eq!(buyers["commodityName"], "Agricium");
        assert_eq!(buyers["commodityQuantityInScu"], 32);
        assert_eq!(buyers["locationNamesType"], "blacklist");

        let itin = build_itinerary_body(
            &json!({"ship": "Freelancer", "invest": 50000}),
            "Stanton > A",
            "Stanton > B",
            vec![],
        );
        assert_eq!(itin["origin"], "Stanton > A");
        assert_eq!(itin["destination"], "Stanton > B");
        assert_eq!(itin["allowableDetour"], 25);
    }

    #[test]
    fn cache_stats_sources_is_array() {
        let clients = EconomyClients::from_env();
        let stats = clients.cache_stats();
        let sources = stats["sources"].as_array().expect("sources array");
        assert_eq!(sources.len(), 4);
        assert_eq!(sources[0]["source"], "seed");
        assert_eq!(sources[3]["source"], "sc-wiki");
    }

    #[test]
    fn blueprint_score() {
        assert_eq!(score_blueprint_match("p4-ar", "P4-AR", "", "guns"), 100);
        assert!(score_blueprint_match("quant", "Quantanium", "", "") >= 60);
        assert_eq!(score_blueprint_match("", "x", "", ""), 0);
    }
}
