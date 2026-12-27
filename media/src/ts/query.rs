// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! TS6 HTTP Query (`:10080` + `x-api-key`). Not blocked on the UDP client.

use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::Value;

const QUERY_COOLDOWN_MS: i64 = 5 * 60_000;

/// Skip TS6 HTTP Query after auth/timeout failures so polls do not wait 5s each.
#[derive(Clone)]
pub struct QueryCooldown {
    until_ms: std::sync::Arc<Mutex<i64>>,
    ttl_ms: i64,
}

impl QueryCooldown {
    pub fn new(ttl_ms: i64) -> Self {
        Self {
            until_ms: std::sync::Arc::new(Mutex::new(0)),
            ttl_ms,
        }
    }

    pub fn note_failure(&self, message: &str, now_ms: i64) {
        let m = message.to_ascii_lowercase();
        let transient = m.contains("401")
            || m.contains("403")
            || m.contains("timeout")
            || m.contains("invalid api")
            || m.contains("connection refused")
            || m.contains("econnrefused")
            || m.contains("enotfound")
            || m.contains("ehostunreach")
            || m.contains("socket hang up");
        if transient {
            *self.until_ms.lock().expect("cooldown") = now_ms + self.ttl_ms;
        }
    }

    pub fn reject_reason(&self, now_ms: i64) -> Option<String> {
        let until = *self.until_ms.lock().expect("cooldown");
        if until > now_ms {
            Some("TS6 HTTP Query cooldown".into())
        } else {
            None
        }
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[derive(Clone)]
pub struct QueryClient {
    host: String,
    port: u16,
    api_key: String,
    http: reqwest::Client,
    cooldown: QueryCooldown,
    group_cache: std::sync::Arc<Mutex<(i64, std::collections::HashMap<String, String>)>>,
}

impl QueryClient {
    pub fn new(
        host: impl Into<String>,
        port: u16,
        api_key: impl Into<String>,
    ) -> Result<Self, String> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|e| e.to_string())?;
        Ok(Self {
            host: host.into(),
            port,
            api_key: api_key.into(),
            http,
            cooldown: QueryCooldown::new(QUERY_COOLDOWN_MS),
            group_cache: std::sync::Arc::new(Mutex::new((0, std::collections::HashMap::new()))),
        })
    }

    async fn get(&self, path: &str) -> Result<(u16, String), String> {
        if let Some(reason) = self.cooldown.reject_reason(now_ms()) {
            return Err(reason);
        }
        let url = format!("http://{}:{}{path}", self.host, self.port);
        let mut req = self.http.get(&url).header("Accept", "application/json");
        if !self.api_key.is_empty() {
            req = req.header("x-api-key", &self.api_key);
        }
        let res = match req.send().await {
            Ok(res) => res,
            Err(e) => {
                let msg = e.to_string();
                self.cooldown.note_failure(&msg, now_ms());
                return Err(msg);
            }
        };
        let status = res.status().as_u16();
        let body = res.text().await.unwrap_or_default();
        if status == 401 || status == 403 {
            self.cooldown
                .note_failure(&format!("{status} unauthorized"), now_ms());
        }
        Ok((status, body))
    }

    pub async fn client_update(&self, body: &serde_json::Value) -> Result<(), String> {
        let (status, text) = self.post_json("/1/clientupdate?sid=1", body).await?;
        if !(200..300).contains(&status) {
            return Err(format!("clientupdate status={status} body={text}"));
        }
        Ok(())
    }

    pub async fn channel_edit(
        &self,
        cid: u64,
        topic: Option<&str>,
        description: Option<&str>,
    ) -> Result<(), String> {
        let mut obj = serde_json::Map::new();
        obj.insert("cid".into(), Value::from(cid));
        if let Some(t) = topic {
            obj.insert("channel_topic".into(), Value::from(t));
        }
        if let Some(d) = description {
            obj.insert("channel_description".into(), Value::from(d));
        }
        let (status, text) = self
            .post_json("/1/channeledit?sid=1", &Value::Object(obj))
            .await?;
        if !(200..300).contains(&status) {
            return Err(format!("channeledit status={status} body={text}"));
        }
        Ok(())
    }

    async fn post_json(
        &self,
        path: &str,
        body: &serde_json::Value,
    ) -> Result<(u16, String), String> {
        if let Some(reason) = self.cooldown.reject_reason(now_ms()) {
            return Err(reason);
        }
        let url = format!("http://{}:{}{path}", self.host, self.port);
        let mut req = self
            .http
            .post(&url)
            .header("Accept", "application/json")
            .header("content-type", "application/json")
            .json(body);
        if !self.api_key.is_empty() {
            req = req.header("x-api-key", &self.api_key);
        }
        let res = match req.send().await {
            Ok(res) => res,
            Err(e) => {
                let msg = e.to_string();
                self.cooldown.note_failure(&msg, now_ms());
                return Err(msg);
            }
        };
        let status = res.status().as_u16();
        let text = res.text().await.unwrap_or_default();
        if status == 401 || status == 403 {
            self.cooldown
                .note_failure(&format!("{status} unauthorized"), now_ms());
        }
        Ok((status, text))
    }

    pub fn from_env() -> Option<Self> {
        let host = std::env::var("TS6_QUERY_HOST")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| {
                std::env::var("TS6_HOST")
                    .ok()
                    .filter(|s| !s.trim().is_empty())
            })?;
        let key = std::env::var("TS6_API_KEY")
            .ok()
            .filter(|s| !s.trim().is_empty())?;
        let port = std::env::var("TS6_QUERY_PORT")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(10080);
        Self::new(host, port, key).ok()
    }

    pub async fn server_group_list(&self) -> Result<Vec<QueryServerGroup>, String> {
        let (status, body) = self.get("/1/servergrouplist").await?;
        if status != 200 {
            return Err(format!("servergrouplist status={status}"));
        }
        let parsed = parse_server_group_list(&body);
        if !parsed.is_empty() {
            let mut cache = self.group_cache.lock().expect("group_cache");
            cache.0 = now_ms() + 5 * 60_000;
            cache.1 = parsed
                .iter()
                .map(|g| (g.sgid.clone(), g.name.clone()))
                .collect();
        }
        Ok(parsed)
    }

    pub async fn server_group_map(&self) -> std::collections::HashMap<String, String> {
        let now = now_ms();
        {
            let cache = self.group_cache.lock().expect("group_cache");
            if cache.0 > now && !cache.1.is_empty() {
                return cache.1.clone();
            }
        }
        let _ = self.server_group_list().await;
        self.group_cache.lock().expect("group_cache").1.clone()
    }

    pub async fn expand_group_tokens(&self, raw: &[String]) -> Vec<String> {
        if raw.is_empty() {
            return Vec::new();
        }
        let map = self.server_group_map().await;
        expand_tokens_with_map(raw, &map)
    }

    pub async fn server_group_client_ids(&self, sgid: i64) -> Result<Vec<i64>, String> {
        let (status, body) = self
            .get(&format!("/1/servergroupclientlist?sid=1&sgid={sgid}"))
            .await?;
        if !(200..300).contains(&status) {
            return Err(format!("sgid {sgid} list HTTP {status}"));
        }
        Ok(parse_member_db_ids(&body))
    }

    pub async fn server_group_del_client(&self, sgid: i64, cldbid: i64) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/servergroupdelclient?sid=1",
                &serde_json::json!({ "sgid": sgid, "cldbid": cldbid }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("sgid {sgid} cldbid {cldbid}: {e}"))
    }

    pub async fn server_group_add_client(&self, sgid: i64, cldbid: i64) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/servergroupaddclient?sid=1",
                &serde_json::json!({ "sgid": sgid, "cldbid": cldbid }),
            )
            .await?;
        check_query_response(status, &body, &[2561])
            .map_err(|e| format!("sgid {sgid} cldbid {cldbid}: {e}"))
    }

    pub async fn client_db_id_for_clid(&self, clid: i32) -> Result<i64, String> {
        let (status, body) = self
            .get(&format!("/1/clientinfo?sid=1&clid={clid}"))
            .await?;
        check_query_response(status, &body, &[])?;
        parse_member_db_ids(&body)
            .into_iter()
            .next()
            .ok_or_else(|| format!("clientinfo missing client_database_id for clid {clid}"))
    }

    pub async fn client_kick(
        &self,
        clid: i32,
        reason_id: i32,
        reason_msg: &str,
    ) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/clientkick?sid=1",
                &serde_json::json!({
                    "clid": clid,
                    "reasonid": reason_id,
                    "reasonmsg": reason_msg,
                }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("clientkick failed: {e}"))
    }

    pub async fn ban_client(
        &self,
        clid: i32,
        duration_secs: u64,
        reason: &str,
    ) -> Result<Option<i64>, String> {
        let (status, body) = self
            .post_json(
                "/1/banclient?sid=1",
                &serde_json::json!({
                    "clid": clid,
                    "time": duration_secs,
                    "banreason": reason,
                }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("banclient failed: {e}"))?;
        Ok(parse_ban_id(&body))
    }

    pub async fn ban_add_uid(
        &self,
        uid: &str,
        duration_secs: u64,
        reason: &str,
    ) -> Result<Option<i64>, String> {
        let (status, body) = self
            .post_json(
                "/1/banadd?sid=1",
                &serde_json::json!({
                    "uid": uid,
                    "time": duration_secs,
                    "banreason": reason,
                }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("banadd failed: {e}"))?;
        Ok(parse_ban_id(&body))
    }

    pub async fn ban_del(&self, ban_id: i64) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/bandel?sid=1",
                &serde_json::json!({ "banid": ban_id }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("bandel failed: {e}"))
    }

    pub async fn ban_list(&self) -> Result<Vec<QueryBanRow>, String> {
        let (status, body) = self.get("/1/banlist?sid=1").await?;
        check_query_response(status, &body, &[1281])
            .map_err(|e| format!("banlist failed: {e}"))?;
        if response_status_code(&body) == Some(1281)
            || body.contains("database empty result set")
        {
            return Ok(Vec::new());
        }
        Ok(parse_ban_list(&body))
    }

    pub async fn send_server_message(&self, message: &str) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/sendtextmessage?sid=1",
                &serde_json::json!({
                    "targetmode": 3,
                    "target": 1,
                    "msg": message,
                }),
            )
            .await?;
        check_query_response(status, &body, &[])
            .map_err(|e| format!("sendtextmessage (server) failed: {e}"))
    }

    pub async fn channel_list(&self) -> Result<Vec<QueryChannel>, String> {
        let (status, body) = self.get("/1/channellist").await?;
        if status != 200 {
            return Err(format!("channellist status={status}"));
        }
        Ok(parse_channel_list(&body))
    }

    pub async fn resolve_channel(&self, query: &str) -> Result<QueryChannel, String> {
        let q = query.trim();
        if q.is_empty() {
            return Err("channel required".into());
        }
        let list = self.channel_list().await?;
        if let Ok(id) = q.parse::<u64>()
            && let Some(ch) = list.iter().find(|c| c.cid == id) {
                return Ok(ch.clone());
            }
        let lower = q.to_ascii_lowercase();
        let exact = list.iter().find(|c| c.name.eq_ignore_ascii_case(q));
        if let Some(ch) = exact {
            return Ok(ch.clone());
        }
        let starts = list
            .iter()
            .find(|c| c.name.to_ascii_lowercase().starts_with(&lower));
        if let Some(ch) = starts {
            return Ok(ch.clone());
        }
        let contains = list
            .iter()
            .find(|c| c.name.to_ascii_lowercase().contains(&lower));
        contains
            .cloned()
            .ok_or_else(|| format!("No channel matching '{q}'."))
    }

    pub async fn client_move(&self, clid: i32, cid: u64) -> Result<(), String> {
        let (status, body) = self
            .post_json(
                "/1/clientmove?sid=1",
                &serde_json::json!({ "clid": clid, "cid": cid }),
            )
            .await?;
        check_query_response(status, &body, &[770])
            .map_err(|e| format!("clientmove failed: {e}"))
    }

    /// GET /1/clientlist with channel ids. The UDP `clientlist` reply often omits `cid`.
    pub async fn client_list_presence(&self) -> Result<Vec<crate::ts::PresenceClient>, String> {
        let (status, body) = self.get("/1/clientlist?-uid&-groups").await?;
        if status != 200 {
            return Err(format!(
                "clientlist status={status} body={}",
                body.chars().take(120).collect::<String>()
            ));
        }
        let v: Value = serde_json::from_str(&body).map_err(|e| e.to_string())?;
        let rows = v
            .get("body")
            .and_then(|b| b.as_array())
            .or_else(|| v.as_array())
            .cloned()
            .unwrap_or_default();
        let group_map = self.server_group_map().await;
        Ok(rows
            .iter()
            .filter_map(|row| {
                let id = row
                    .get("clid")
                    .or_else(|| row.get("client_id"))
                    .and_then(|n| {
                        n.as_i64()
                            .or_else(|| n.as_str().and_then(|s| s.parse().ok()))
                    })
                    .unwrap_or(0) as i32;
                if id == 0 {
                    return None;
                }
                let channel_id = row
                    .get("cid")
                    .or_else(|| row.get("client_channel_id"))
                    .and_then(|n| {
                        n.as_i64()
                            .or_else(|| n.as_str().and_then(|s| s.parse().ok()))
                    })
                    .unwrap_or(0) as u64;
                let client_type = row
                    .get("client_type")
                    .and_then(|n| {
                        n.as_i64()
                            .or_else(|| n.as_str().and_then(|s| s.parse().ok()))
                    })
                    .unwrap_or(0) as i32;
                let nickname = row
                    .get("client_nickname")
                    .or_else(|| row.get("nickname"))
                    .and_then(|n| n.as_str())
                    .unwrap_or("")
                    .to_string();
                let uid = row
                    .get("client_unique_identifier")
                    .and_then(|n| n.as_str())
                    .unwrap_or("")
                    .to_string();
                let raw_groups: Vec<String> = row
                    .get("client_servergroups")
                    .and_then(|n| n.as_str())
                    .map(|s| {
                        s.split(',')
                            .map(|p| p.trim().to_string())
                            .filter(|p| !p.is_empty())
                            .collect()
                    })
                    .unwrap_or_default();
                let database_id = row
                    .get("client_database_id")
                    .or_else(|| row.get("cldbid"))
                    .and_then(|n| {
                        n.as_i64()
                            .or_else(|| n.as_str().and_then(|s| s.parse().ok()))
                    })
                    .unwrap_or(0);
                let server_groups = expand_tokens_with_map(&raw_groups, &group_map);
                Some(crate::ts::PresenceClient {
                    id,
                    database_id,
                    channel_id,
                    client_type,
                    nickname,
                    uid,
                    server_groups,
                })
            })
            .collect())
    }

    /// GET /1/clientlist?-groups — nickname + client_servergroups.
    pub async fn client_list_groups(&self) -> Result<Vec<QueryClientRow>, String> {
        let (status, body) = self.get("/1/clientlist?-groups").await?;
        if status != 200 {
            return Err(format!(
                "clientlist status={status} body={}",
                body.chars().take(120).collect::<String>()
            ));
        }
        Ok(parse_client_list(&body))
    }

    pub async fn groups_for_clid(&self, clid: i32) -> Vec<String> {
        match self.client_list_groups().await {
            Ok(rows) => {
                let raw = rows
                    .into_iter()
                    .find(|r| r.clid == clid)
                    .map(|r| r.server_groups)
                    .unwrap_or_default();
                self.expand_group_tokens(&raw).await
            }
            Err(e) => {
                tracing::warn!(error = %e, clid, "HTTP Query groups failed");
                Vec::new()
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct QueryClientRow {
    pub clid: i32,
    pub nickname: String,
    pub uid: String,
    pub cid: u64,
    pub server_groups: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct QueryChannel {
    pub cid: u64,
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QueryServerGroup {
    pub sgid: String,
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QueryBanRow {
    pub ban_id: i64,
    pub ip: String,
    pub name: String,
    pub uid: String,
    pub last_nickname: String,
    pub created: i64,
    pub duration: i64,
    pub invoker_name: String,
    pub reason: String,
}

fn response_status_code(body: &str) -> Option<i32> {
    let v = serde_json::from_str::<Value>(body).ok()?;
    let st = v.get("status")?.as_object()?;
    st.get("code").and_then(json_i32)
}

/// Validate a TS6 HTTP WebQuery response (both HTTP status and embedded `status.code`).
pub fn check_query_response(
    http_status: u16,
    body: &str,
    allow_codes: &[i32],
) -> Result<(), String> {
    if let Ok(v) = serde_json::from_str::<Value>(body)
        && let Some(st) = v.get("status").and_then(|s| s.as_object())
        && let Some(code) = st.get("code").and_then(json_i32)
    {
        if code == 0 || allow_codes.contains(&code) {
            if (200..300).contains(&http_status) || allow_codes.contains(&code) {
                return Ok(());
            }
        } else {
            let msg = st
                .get("message")
                .and_then(|m| m.as_str())
                .unwrap_or("unknown error");
            let extra = st
                .get("extra_msg")
                .and_then(|m| m.as_str())
                .filter(|s| !s.is_empty());
            let detail = match extra {
                Some(e) => format!("{msg} ({e})"),
                None => msg.to_string(),
            };
            return Err(format!("TS error {code}: {detail}"));
        }
    }
    if !(200..300).contains(&http_status) {
        return Err(format!(
            "HTTP {http_status}: {}",
            body.chars().take(120).collect::<String>()
        ));
    }
    Ok(())
}

pub fn parse_ban_id(body: &str) -> Option<i64> {
    if let Ok(v) = serde_json::from_str::<Value>(body) {
        let candidates = if let Some(arr) = v.as_array() {
            arr.as_slice()
        } else if let Some(arr) = v.get("body").and_then(|b| b.as_array()) {
            arr.as_slice()
        } else if let Some(arr) = v.get("data").and_then(|b| b.as_array()) {
            arr.as_slice()
        } else {
            std::slice::from_ref(&v)
        };
        for row in candidates {
            if let Some(id) = row
                .get("banid")
                .or_else(|| row.get("ban_id"))
                .and_then(|x| {
                    x.as_i64()
                        .or_else(|| x.as_str().and_then(|s| s.parse().ok()))
                })
                .filter(|&n| n > 0)
            {
                return Some(id);
            }
        }
        return None;
    }
    for part in body.split(|c: char| c.is_whitespace() || c == '|') {
        if let Some((k, val)) = part.split_once('=')
            && k == "banid"
            && let Ok(id) = val.parse::<i64>()
            && id > 0
        {
            return Some(id);
        }
    }
    None
}

pub fn parse_ban_list(body: &str) -> Vec<QueryBanRow> {
    let Ok(v) = serde_json::from_str::<Value>(body) else {
        return parse_pipe_ban_list(body);
    };
    let arr = if let Some(a) = v.as_array() {
        a.clone()
    } else if let Some(a) = v.get("body").and_then(|b| b.as_array()) {
        a.clone()
    } else if let Some(a) = v.get("data").and_then(|b| b.as_array()) {
        a.clone()
    } else if v.is_object() && (v.get("banid").is_some() || v.get("ban_id").is_some()) {
        vec![v]
    } else {
        return Vec::new();
    };
    arr.into_iter().filter_map(ban_row_from_json).collect()
}

fn json_i64(v: &Value) -> Option<i64> {
    v.as_i64()
        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
}

fn ban_row_from_json(v: Value) -> Option<QueryBanRow> {
    let ban_id = v
        .get("banid")
        .or_else(|| v.get("ban_id"))
        .and_then(json_i64)?;
    if ban_id <= 0 {
        return None;
    }
    let s = |key: &str| {
        v.get(key)
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string()
    };
    Some(QueryBanRow {
        ban_id,
        ip: s("ip"),
        name: s("name"),
        uid: s("uid"),
        last_nickname: s("lastnickname"),
        created: v.get("created").and_then(json_i64).unwrap_or(0),
        duration: v.get("duration").and_then(json_i64).unwrap_or(0),
        invoker_name: s("invokername"),
        reason: s("reason"),
    })
}

fn parse_pipe_ban_list(body: &str) -> Vec<QueryBanRow> {
    body.split('|')
        .filter_map(|chunk| {
            let mut row = QueryBanRow {
                ban_id: 0,
                ip: String::new(),
                name: String::new(),
                uid: String::new(),
                last_nickname: String::new(),
                created: 0,
                duration: 0,
                invoker_name: String::new(),
                reason: String::new(),
            };
            for part in chunk.split_whitespace() {
                if let Some((k, val)) = part.split_once('=') {
                    let unesc = val.replace("\\s", " ");
                    match k {
                        "banid" => row.ban_id = val.parse().unwrap_or(0),
                        "ip" => row.ip = unesc,
                        "name" => row.name = unesc,
                        "uid" => row.uid = unesc,
                        "lastnickname" => row.last_nickname = unesc,
                        "created" => row.created = val.parse().unwrap_or(0),
                        "duration" => row.duration = val.parse().unwrap_or(0),
                        "invokername" => row.invoker_name = unesc,
                        "reason" => row.reason = unesc,
                        _ => {}
                    }
                }
            }
            (row.ban_id > 0).then_some(row)
        })
        .collect()
}

pub fn expand_tokens_with_map(
    raw: &[String],
    map: &std::collections::HashMap<String, String>,
) -> Vec<String> {
    let mut out: Vec<String> = Vec::with_capacity(raw.len() * 2);
    for token in raw {
        let t = token.trim();
        if t.is_empty() {
            continue;
        }
        if !out.iter().any(|x| x == t) {
            out.push(t.to_string());
        }
        if let Some(name) = map.get(t)
            && !name.is_empty()
            && !out.iter().any(|x| x == name)
        {
            out.push(name.clone());
        }
    }
    out
}

pub fn parse_server_group_list(body: &str) -> Vec<QueryServerGroup> {
    let Ok(v) = serde_json::from_str::<Value>(body) else {
        return body
            .split('|')
            .filter_map(|chunk| {
                let mut sgid = String::new();
                let mut name = String::new();
                for part in chunk.split_whitespace() {
                    if let Some((k, val)) = part.split_once('=') {
                        match k {
                            "sgid" => sgid = val.to_string(),
                            "name" => name = val.replace("\\s", " "),
                            _ => {}
                        }
                    }
                }
                if sgid.is_empty() || name.is_empty() {
                    None
                } else {
                    Some(QueryServerGroup { sgid, name })
                }
            })
            .collect();
    };
    let arr = if let Some(a) = v.as_array() {
        a.clone()
    } else if let Some(a) = v.get("body").and_then(|b| b.as_array()) {
        a.clone()
    } else if let Some(a) = v.get("data").and_then(|b| b.as_array()) {
        a.clone()
    } else {
        return Vec::new();
    };
    arr.into_iter()
        .filter_map(|row| {
            let sgid = row
                .get("sgid")
                .and_then(|x| {
                    x.as_str()
                        .map(str::to_string)
                        .or_else(|| x.as_i64().map(|n| n.to_string()))
                })?
                .trim()
                .to_string();
            let name = row
                .get("name")
                .and_then(|x| x.as_str())?
                .trim()
                .to_string();
            if sgid.is_empty() || name.is_empty() {
                None
            } else {
                Some(QueryServerGroup { sgid, name })
            }
        })
        .collect()
}

/// Client database ids from a servergroupclientlist body.
pub fn parse_member_db_ids(body: &str) -> Vec<i64> {
    let Ok(v) = serde_json::from_str::<Value>(body) else {
        return Vec::new();
    };
    let rows = if let Some(arr) = v.as_array() {
        arr.clone()
    } else {
        for key in ["body", "data", "clients", "rows"] {
            if let Some(arr) = v.get(key).and_then(|x| x.as_array()) {
                return ids_from_rows(arr);
            }
        }
        return ids_from_rows(std::slice::from_ref(&v));
    };
    ids_from_rows(&rows)
}

fn ids_from_rows(rows: &[Value]) -> Vec<i64> {
    let mut out = Vec::new();
    for row in rows {
        let raw = row
            .get("cldbid")
            .or_else(|| row.get("client_database_id"))
            .or_else(|| row.get("cdb_id"));
        let n = raw
            .and_then(|v| {
                v.as_i64()
                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
            })
            .unwrap_or(0);
        if n > 0 && !out.contains(&n) {
            out.push(n);
        }
    }
    out
}

pub fn parse_client_list(body: &str) -> Vec<QueryClientRow> {
    let Ok(v) = serde_json::from_str::<Value>(body) else {
        return parse_pipe_list(body);
    };
    let arr = if v.is_array() {
        v.as_array().cloned().unwrap_or_default()
    } else if let Some(a) = v.get("body").and_then(|b| b.as_array()) {
        a.clone()
    } else if let Some(a) = v.get("data").and_then(|b| b.as_array()) {
        a.clone()
    } else if v.is_object() {
        vec![v]
    } else {
        return parse_pipe_list(body);
    };
    arr.into_iter().filter_map(row_from_json).collect()
}

fn row_from_json(v: Value) -> Option<QueryClientRow> {
    let clid = v
        .get("clid")
        .or_else(|| v.get("client_id"))
        .and_then(json_i32)?;
    let nickname = v
        .get("client_nickname")
        .or_else(|| v.get("nickname"))
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    let uid = v
        .get("client_unique_identifier")
        .or_else(|| v.get("uid"))
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    let cid = v
        .get("cid")
        .or_else(|| v.get("client_channel_id"))
        .and_then(json_u64)
        .unwrap_or(0);
    let groups = v
        .get("client_servergroups")
        .or_else(|| v.get("serverGroups"))
        .map(parse_groups)
        .unwrap_or_default();
    Some(QueryClientRow {
        clid,
        nickname,
        uid,
        cid,
        server_groups: groups,
    })
}

fn parse_groups(v: &Value) -> Vec<String> {
    if let Some(s) = v.as_str() {
        return s
            .split(',')
            .map(str::trim)
            .filter(|x| !x.is_empty())
            .map(str::to_string)
            .collect();
    }
    if let Some(a) = v.as_array() {
        return a
            .iter()
            .filter_map(|x| {
                x.as_str()
                    .map(str::to_string)
                    .or_else(|| x.as_i64().map(|n| n.to_string()))
            })
            .collect();
    }
    Vec::new()
}

fn json_i32(v: &Value) -> Option<i32> {
    v.as_i64()
        .map(|n| n as i32)
        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
}

fn json_u64(v: &Value) -> Option<u64> {
    v.as_u64()
        .or_else(|| v.as_i64().map(|n| n as u64))
        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
}

pub fn parse_channel_list(body: &str) -> Vec<QueryChannel> {
    let Ok(v) = serde_json::from_str::<Value>(body) else {
        return parse_pipe_channels(body);
    };
    let arr = if v.is_array() {
        v.as_array().cloned().unwrap_or_default()
    } else if let Some(a) = v.get("body").and_then(|b| b.as_array()) {
        a.clone()
    } else if let Some(a) = v.get("data").and_then(|b| b.as_array()) {
        a.clone()
    } else {
        return parse_pipe_channels(body);
    };
    arr.into_iter()
        .filter_map(|row| {
            let cid = row
                .get("cid")
                .or_else(|| row.get("channel_id"))
                .and_then(json_u64)?;
            let name = row
                .get("channel_name")
                .or_else(|| row.get("name"))
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string();
            Some(QueryChannel { cid, name })
        })
        .collect()
}

fn parse_pipe_channels(body: &str) -> Vec<QueryChannel> {
    body.split('|')
        .filter_map(|chunk| {
            let mut cid = 0u64;
            let mut name = String::new();
            for part in chunk.split_whitespace() {
                if let Some((k, v)) = part.split_once('=') {
                    match k {
                        "cid" => cid = v.parse().unwrap_or(0),
                        "channel_name" => name = v.replace("\\s", " "),
                        _ => {}
                    }
                }
            }
            if cid == 0 {
                None
            } else {
                Some(QueryChannel { cid, name })
            }
        })
        .collect()
}

fn parse_pipe_list(body: &str) -> Vec<QueryClientRow> {
    body.split('|')
        .filter_map(|chunk| {
            let mut clid = 0i32;
            let mut nickname = String::new();
            let mut uid = String::new();
            let mut cid = 0u64;
            let mut groups = Vec::new();
            for part in chunk.split_whitespace() {
                if let Some((k, v)) = part.split_once('=') {
                    match k {
                        "clid" => clid = v.parse().unwrap_or(0),
                        "client_nickname" => nickname = v.replace("\\s", " "),
                        "client_unique_identifier" => uid = v.to_string(),
                        "cid" => cid = v.parse().unwrap_or(0),
                        "client_servergroups" => {
                            groups = v
                                .split(',')
                                .map(str::to_string)
                                .filter(|s| !s.is_empty())
                                .collect();
                        }
                        _ => {}
                    }
                }
            }
            if clid == 0 && nickname.is_empty() {
                None
            } else {
                Some(QueryClientRow {
                    clid,
                    nickname,
                    uid,
                    cid,
                    server_groups: groups,
                })
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_json_array() {
        let body =
            r#"[{"clid":"3","client_nickname":"grafcv","client_servergroups":"6,7","cid":"1"}]"#;
        let rows = parse_client_list(body);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].clid, 3);
        assert_eq!(rows[0].nickname, "grafcv");
        assert_eq!(rows[0].server_groups, ["6", "7"]);
        assert_eq!(rows[0].cid, 1);
    }

    #[test]
    fn server_group_list_parses_and_expands_numeric_ids() {
        let body = r#"{"body":[{"sgid":"6","name":"Server Admin"},{"sgid":9,"name":"Member"}]}"#;
        let groups = parse_server_group_list(body);
        assert_eq!(
            groups,
            vec![
                QueryServerGroup {
                    sgid: "6".into(),
                    name: "Server Admin".into()
                },
                QueryServerGroup {
                    sgid: "9".into(),
                    name: "Member".into()
                },
            ]
        );
        let map: std::collections::HashMap<String, String> =
            groups.into_iter().map(|g| (g.sgid, g.name)).collect();
        let expanded = expand_tokens_with_map(&["6".into(), "9".into()], &map);
        assert_eq!(expanded, vec!["6", "Server Admin", "9", "Member"]);
    }

    #[test]
    fn cooldown_blocks_the_next_query_after_auth_failure() {
        let cd = QueryCooldown::new(60_000);
        assert!(cd.reject_reason(1_000).is_none());
        cd.note_failure("401 unauthorized", 1_000);
        assert_eq!(
            cd.reject_reason(1_500).as_deref(),
            Some("TS6 HTTP Query cooldown")
        );
        assert!(cd.reject_reason(70_000).is_none());
        cd.note_failure("not a transient problem", 80_000);
        assert!(cd.reject_reason(80_100).is_none());
    }

    #[tokio::test]
    async fn post_auth_failure_arms_cooldown_for_the_next_get() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let gets = std::sync::Arc::new(std::sync::atomic::AtomicU32::new(0));
        let gets_bg = std::sync::Arc::clone(&gets);
        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                let gets_bg = std::sync::Arc::clone(&gets_bg);
                tokio::spawn(async move {
                    let mut buf = vec![0u8; 2048];
                    let _ = sock.read(&mut buf).await;
                    let head = String::from_utf8_lossy(&buf);
                    let body = if head.starts_with("POST") {
                        "{\"error\":\"unauthorized\"}"
                    } else {
                        gets_bg.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                        "[]"
                    };
                    let status = if head.starts_with("POST") { 401 } else { 200 };
                    let resp = format!(
                        "HTTP/1.1 {status} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                });
            }
        });
        let client = QueryClient::new(addr.ip().to_string(), addr.port(), "k").unwrap();
        let posted = client
            .post_json(
                "/1/servergroupdelclient?sid=1",
                &serde_json::json!({"sgid": 1}),
            )
            .await
            .unwrap();
        assert_eq!(posted.0, 401);
        let next = client.get("/1/servergroupclientlist?sid=1&sgid=1").await;
        assert!(next.as_ref().unwrap_err().contains("cooldown"), "{next:?}");
        assert_eq!(gets.load(std::sync::atomic::Ordering::SeqCst), 0);
    }

    #[test]
    fn check_query_response_validates_http_and_ts_codes() {
        assert!(check_query_response(200, r#"{"status":{"code":0,"message":"ok"}}"#, &[]).is_ok());
        assert!(
            check_query_response(
                200,
                r#"{"status":{"code":770,"message":"already member of channel"}}"#,
                &[770]
            )
            .is_ok()
        );
        assert!(
            check_query_response(
                500,
                r#"{"status":{"code":1281,"message":"database empty result set"}}"#,
                &[1281]
            )
            .is_ok()
        );
        let err = check_query_response(
            200,
            r#"{"status":{"code":2568,"message":"insufficient client permissions","extra_msg":"failed_permid=150"}}"#,
            &[],
        )
        .unwrap_err();
        assert!(err.contains("2568"));
        assert!(err.contains("failed_permid=150"));
        assert!(check_query_response(502, "bad gateway", &[]).is_err());
    }

    #[test]
    fn parse_ban_id_and_list_support_json_and_pipe() {
        assert_eq!(parse_ban_id(r#"{"body":[{"banid":42}]}"#), Some(42));
        assert_eq!(parse_ban_id("banid=17"), Some(17));
        let json_body = r#"{"body":[{"banid":"12","uid":"abc=","lastnickname":"Rowdy","duration":"3600","reason":"spam","invokername":"Boss","created":"100"}]}"#;
        let rows = parse_ban_list(json_body);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].ban_id, 12);
        assert_eq!(rows[0].uid, "abc=");
        assert_eq!(rows[0].last_nickname, "Rowdy");
        assert_eq!(rows[0].duration, 3600);
        assert_eq!(rows[0].reason, "spam");

        let pipe_body =
            "banid=9 uid=xyz= lastnickname=Bad\\sGuy duration=0 reason=griefing invokername=Admin";
        let pipe_rows = parse_ban_list(pipe_body);
        assert_eq!(pipe_rows.len(), 1);
        assert_eq!(pipe_rows[0].ban_id, 9);
        assert_eq!(pipe_rows[0].last_nickname, "Bad Guy");
        assert_eq!(pipe_rows[0].reason, "griefing");
    }

    #[tokio::test]
    async fn webquery_admin_endpoints_roundtrip_and_handle_empty_banlist() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                tokio::spawn(async move {
                    let mut buf = vec![0u8; 4096];
                    let n = sock.read(&mut buf).await.unwrap_or(0);
                    let req = String::from_utf8_lossy(&buf[..n]);
                    let first = req.lines().next().unwrap_or("");
                    let body = if first.contains("/1/clientkick") {
                        r#"{"status":{"code":0,"message":"ok"}}"#
                    } else if first.contains("/1/banclient") {
                        r#"{"body":[{"banid":55}],"status":{"code":0,"message":"ok"}}"#
                    } else if first.contains("/1/banlist") {
                        r#"{"status":{"code":1281,"message":"database empty result set"}}"#
                    } else if first.contains("/1/bandel") {
                        r#"{"status":{"code":0,"message":"ok"}}"#
                    } else if first.contains("/1/servergroupaddclient") {
                        r#"{"status":{"code":2561,"message":"duplicate entry"}}"#
                    } else {
                        r#"{"status":{"code":0,"message":"ok"}}"#
                    };
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                });
            }
        });

        let client = QueryClient::new(addr.ip().to_string(), addr.port(), "secret").unwrap();
        client.client_kick(7, 5, "rule violation").await.unwrap();
        assert_eq!(client.ban_client(7, 3600, "spam").await.unwrap(), Some(55));
        assert!(client.ban_list().await.unwrap().is_empty());
        client.ban_del(55).await.unwrap();
        client.server_group_add_client(6, 42).await.unwrap();
    }
}
