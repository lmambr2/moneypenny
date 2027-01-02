// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Option A live session: tsclient-rs + HTTP Query groups.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering};
use std::time::Duration;

use tokio::sync::{Mutex, broadcast};
use tsclient_rs::{self, Client, ClientOptions, EventMap};

use crate::ts::query::QueryClient;
use crate::ts::{
    CODEC_OPUS_MUSIC, OpusPacket, PresenceClient, Result, Target, TsError, TsEvent, TsSession,
};

#[derive(Clone, Debug)]
pub struct TsConnectConfig {
    pub host: String,
    pub port: u16,
    pub nick: String,
    pub server_password: Option<String>,
    pub default_channel: Option<String>,
    pub identity_path: PathBuf,
    pub query_host: String,
    pub query_port: u16,
    pub api_key: String,
}

impl TsConnectConfig {
    pub fn from_env(data_dir: &Path) -> Option<Self> {
        let host = std::env::var("TS6_HOST").ok().filter(|s| !s.is_empty())?;
        let port = std::env::var("TS6_PORT")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(9987);
        let nick = std::env::var("TS6_NICK")
            .or_else(|_| std::env::var("BOT_NICKNAME"))
            .unwrap_or_else(|_| "Moneypenny".into());
        Some(Self {
            host: host.clone(),
            port,
            nick,
            server_password: std::env::var("TS6_SERVER_PASSWORD")
                .ok()
                .filter(|s| !s.is_empty()),
            default_channel: std::env::var("DEFAULT_CHANNEL")
                .ok()
                .filter(|s| !s.is_empty()),
            identity_path: data_dir.join("ts-identity.txt"),
            query_host: std::env::var("TS6_QUERY_HOST").unwrap_or(host),
            query_port: std::env::var("TS6_QUERY_PORT")
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(10080),
            api_key: std::env::var("TS6_API_KEY").unwrap_or_default(),
        })
    }
}

pub struct LiveSession {
    tx: broadcast::Sender<TsEvent>,
    /// Held so `tx.send` never fails with "no receivers" before the bot loop subscribes.
    _keep: broadcast::Receiver<TsEvent>,
    client: Mutex<Option<Arc<Client>>>,
    client_id: Arc<AtomicI32>,
    channel_id: Arc<AtomicU64>,
    connected: Arc<AtomicBool>,
    config: TsConnectConfig,
    query: Option<QueryClient>,
    closing: AtomicBool,
    whisper_target: Arc<std::sync::Mutex<Option<tsclient_rs::WhisperTarget>>>,
}

fn clear_connection_atomics(
    connected: &AtomicBool,
    client_id: &AtomicI32,
    channel_id: &AtomicU64,
) {
    connected.store(false, Ordering::SeqCst);
    client_id.store(0, Ordering::SeqCst);
    channel_id.store(0, Ordering::SeqCst);
}

impl LiveSession {
    pub fn new(config: TsConnectConfig) -> Self {
        let (tx, keep) = broadcast::channel(256);
        let query = (!config.api_key.trim().is_empty())
            .then(|| QueryClient::new(&config.query_host, config.query_port, &config.api_key).ok())
            .flatten();
        Self {
            tx,
            _keep: keep,
            client: Mutex::new(None),
            client_id: Arc::new(AtomicI32::new(0)),
            channel_id: Arc::new(AtomicU64::new(0)),
            connected: Arc::new(AtomicBool::new(false)),
            config,
            query,
            closing: AtomicBool::new(false),
            whisper_target: Arc::new(std::sync::Mutex::new(None)),
        }
    }

    pub fn query(&self) -> Option<&QueryClient> {
        self.query.as_ref()
    }

    pub async fn groups_for(&self, clid: i32, fallback: Vec<String>) -> Vec<String> {
        if !fallback.is_empty() {
            if let Some(q) = &self.query {
                return q.expand_group_tokens(&fallback).await;
            }
            return fallback;
        }
        if let Some(q) = &self.query {
            let g = q.groups_for_clid(clid).await;
            if !g.is_empty() {
                return g;
            }
        }
        fallback
    }

    pub async fn connect(&self) -> Result<()> {
        self.closing.store(false, Ordering::SeqCst);
        let identity = load_or_create_identity(&self.config.identity_path)?;
        let addr = format!("{}:{}", self.config.host, self.config.port);
        tracing::info!(addr = %addr, nick = %self.config.nick, "ts connect");
        let opts = ClientOptions {
            server_password: self.config.server_password.clone(),
            default_channel: self.config.default_channel.clone(),
            ..Default::default()
        };
        let mut client = Client::new(identity, addr, self.config.nick.clone(), opts);

        let tx = self.tx.clone();
        let handshake_connected = Arc::new(AtomicBool::new(false));
        {
            let hc = Arc::clone(&handshake_connected);
            let session_connected = Arc::clone(&self.connected);
            let tx = tx.clone();
            client.on_connected(Arc::new(move || {
                hc.store(true, Ordering::SeqCst);
                session_connected.store(true, Ordering::SeqCst);
                let _ = tx.send(TsEvent::Connected);
            }));
        }
        {
            let tx = tx.clone();
            client.on_text_message(Arc::new(move |ev| {
                if let EventMap::TextMessage(m) = ev {
                    tracing::debug!(
                        clid = m.invoker_id,
                        name = %m.invoker_name,
                        body = %m.message,
                        "ts text"
                    );
                    let _ = tx.send(TsEvent::TextMessage {
                        invoker_id: m.invoker_id,
                        invoker_uid: m.invoker_uid.clone(),
                        invoker_name: m.invoker_name.clone(),
                        body: m.message.clone(),
                        invoker_groups: m.invoker_groups.clone(),
                    });
                }
            }));
        }
        {
            let tx = tx.clone();
            client.on_poked(Arc::new(move |ev| {
                if let EventMap::Poked(p) = ev {
                    let _ = tx.send(TsEvent::Poke {
                        invoker_id: p.invoker_id,
                        invoker_uid: p.invoker_uid.clone(),
                        invoker_name: p.invoker_name.clone(),
                        body: p.message.clone(),
                    });
                }
            }));
        }
        {
            let tx = tx.clone();
            client.on_client_enter(Arc::new(move |ev| {
                if let EventMap::ClientEnter(c) = ev {
                    let _ = tx.send(TsEvent::ClientEnter {
                        client_id: c.id,
                        nickname: c.nickname,
                        channel_id: c.channel_id,
                    });
                }
            }));
        }
        {
            let tx = tx.clone();
            client.on_client_leave(Arc::new(move |ev| {
                if let EventMap::ClientLeave(l) = ev {
                    let _ = tx.send(TsEvent::ClientLeave { client_id: l.id });
                }
            }));
        }
        {
            let tx = tx.clone();
            let self_clid = Arc::clone(&self.client_id);
            let self_cid = Arc::clone(&self.channel_id);
            client.on_client_moved(Arc::new(move |ev| {
                if let EventMap::ClientMoved(m) = ev {
                    let own = self_clid.load(Ordering::SeqCst);
                    if own > 0 && m.id == own && m.target_channel_id > 0 {
                        self_cid.store(m.target_channel_id, Ordering::SeqCst);
                    }
                    let _ = tx.send(TsEvent::ClientMoved {
                        client_id: m.id,
                        target_channel_id: m.target_channel_id,
                    });
                }
            }));
        }
        {
            let tx = tx.clone();
            client.on_voice_data(Arc::new(move |ev| {
                if let EventMap::VoiceData(v) = ev {
                    let _ = tx.send(TsEvent::VoiceData {
                        client_id: v.client_id,
                        codec: v.codec as u8,
                        opus: v.data.to_vec(),
                    });
                }
            }));
        }
        {
            let tx = tx.clone();
            let session_connected = Arc::clone(&self.connected);
            let self_clid = Arc::clone(&self.client_id);
            let self_cid = Arc::clone(&self.channel_id);
            let whisper_target = Arc::clone(&self.whisper_target);
            client.on_disconnected(Arc::new(move |ev| {
                *whisper_target.lock().expect("whisper") = None;
                clear_connection_atomics(&session_connected, &self_clid, &self_cid);
                let reason = format!("{ev:?}");
                let _ = tx.send(TsEvent::Disconnected { reason });
            }));
        }

        tokio::time::timeout(Duration::from_secs(25), client.connect())
            .await
            .map_err(|_| TsError::Message("connect timed out".into()))?
            .map_err(|e| TsError::Message(e.to_string()))?;
        match tokio::time::timeout(Duration::from_secs(25), client.wait_connected(None)).await {
            Ok(Ok(())) => {}
            Ok(Err(e)) => tracing::warn!(error = %e, "wait_connected"),
            Err(_) => tracing::warn!("wait_connected timed out"),
        }
        let clid = client.client_id();
        if clid == 0 && !handshake_connected.load(Ordering::SeqCst) {
            clear_connection_atomics(&self.connected, &self.client_id, &self.channel_id);
            return Err(TsError::Message(
                "connect did not reach connected state".into(),
            ));
        }
        let _ = client.exec_command("channelsubscribeall", 3000).await;
        self.client_id.store(clid, Ordering::SeqCst);
        self.channel_id.store(client.channel_id(), Ordering::SeqCst);
        self.connected.store(true, Ordering::SeqCst);
        *self.client.lock().await = Some(Arc::new(client));
        tracing::info!(client_id = clid, "ts connected");
        Ok(())
    }

    pub async fn reconnect(&self) -> Result<()> {
        if self.closing.load(Ordering::SeqCst) {
            return Err(TsError::Message("closing".into()));
        }
        if let Some(c) = self.client.lock().await.take() {
            let _ = c.disconnect().await;
        }
        *self.whisper_target.lock().expect("whisper") = None;
        clear_connection_atomics(&self.connected, &self.client_id, &self.channel_id);
        self.connect().await
    }

    pub async fn close(&self) {
        self.closing.store(true, Ordering::SeqCst);
        if let Some(c) = self.client.lock().await.take() {
            let _ = c.disconnect().await;
        }
        *self.whisper_target.lock().expect("whisper") = None;
        clear_connection_atomics(&self.connected, &self.client_id, &self.channel_id);
    }

    pub fn client_id(&self) -> i32 {
        self.client_id.load(Ordering::SeqCst)
    }

    pub fn channel_id(&self) -> u64 {
        self.channel_id.load(Ordering::SeqCst)
    }

    pub fn is_connected(&self) -> bool {
        self.connected.load(Ordering::SeqCst)
    }

    async fn client_arc(&self) -> Option<Arc<Client>> {
        self.client.lock().await.as_ref().cloned()
    }

    pub async fn update_hud(
        &self,
        client_description: Option<&str>,
        channel_id: Option<u64>,
        channel_topic: Option<&str>,
        channel_description: Option<&str>,
    ) -> Result<()> {
        if let Some(desc) = client_description {
            let truncated: String = desc.chars().take(200).collect();
            if let Some(c) = self.client_arc().await {
                let esc = tsclient_rs::escape(&truncated).0;
                let cmd = format!("clientupdate client_description={esc}");
                if c.exec_command(&cmd, 3000).await.is_err()
                    && let Some(q) = self.query()
                {
                    let _ = q
                        .client_update(&serde_json::json!({ "client_description": truncated }))
                        .await;
                }
            } else if let Some(q) = self.query() {
                let _ = q
                    .client_update(&serde_json::json!({ "client_description": truncated }))
                    .await;
            }
        }
        if let Some(cid) = channel_id.filter(|&id| id > 0)
            && (channel_topic.is_some() || channel_description.is_some())
        {
            if let Some(q) = self.query()
                && q.channel_edit(cid, channel_topic, channel_description)
                    .await
                    .is_ok()
            {
                return Ok(());
            }
            if let Some(c) = self.client_arc().await {
                let mut parts = vec![format!("channeledit cid={cid}")];
                if let Some(t) = channel_topic {
                    let short_t: String = t.chars().take(80).collect();
                    parts.push(format!("channel_topic={}", tsclient_rs::escape(&short_t).0));
                }
                if let Some(d) = channel_description {
                    let short_d: String = d.chars().take(4000).collect();
                    parts.push(format!(
                        "channel_description={}",
                        tsclient_rs::escape(&short_d).0
                    ));
                }
                let _ = c.exec_command(&parts.join(" "), 3000).await;
            }
        }
        Ok(())
    }

    pub async fn list_clients_result(&self) -> Result<Vec<PresenceClient>> {
        let Some(c) = self.client_arc().await else {
            return Err(TsError::NotConnected);
        };
        if let Some(query) = self.query() {
            match query.client_list_presence().await {
                Ok(rows) if rows.iter().any(|r| r.channel_id != 0) => return Ok(rows),
                Ok(_) => {}
                Err(e) => tracing::debug!(error = %e, "query clientlist failed"),
            }
        }
        match c
            .exec_command_with_response("clientlist -uid -groups -cid", 4000)
            .await
        {
            Ok(rows) => {
                let mut list: Vec<PresenceClient> =
                    rows.into_iter().filter_map(row_to_presence).collect();
                if let Some(query) = self.query() {
                    let map = query.server_group_map().await;
                    if !map.is_empty() {
                        for row in &mut list {
                            row.server_groups =
                                crate::ts::query::expand_tokens_with_map(&row.server_groups, &map);
                        }
                    }
                }
                Ok(list)
            }
            Err(e) => {
                tracing::debug!(error = %e, "clientlist failed");
                Err(TsError::Message(e.to_string()))
            }
        }
    }

    pub async fn list_clients(&self) -> Vec<PresenceClient> {
        self.list_clients_result().await.unwrap_or_default()
    }

    pub async fn list_channels(&self) -> Vec<(u64, u64, String)> {
        if let Some(q) = self.query()
            && let Ok(rows) = q.channel_list().await
        {
            return rows.into_iter().map(|c| (c.cid, 0, c.name)).collect();
        }
        let Some(c) = self.client_arc().await else {
            return Vec::new();
        };
        match tsclient_rs::listChannels(&c).await {
            Ok(rows) => rows
                .into_iter()
                .map(|ch| (ch.id, ch.parent_id, ch.name))
                .collect(),
            Err(e) => {
                tracing::debug!(error = %e, "UDP channellist failed");
                Vec::new()
            }
        }
    }

    pub async fn list_server_groups(&self) -> Vec<crate::ts::QueryServerGroup> {
        if let Some(q) = self.query()
            && let Ok(rows) = q.server_group_list().await
        {
            return rows;
        }
        let Some(c) = self.client_arc().await else {
            return Vec::new();
        };
        match c.exec_command_with_response("servergrouplist", 4000).await {
            Ok(rows) => rows
                .into_iter()
                .filter_map(|row| {
                    let sgid = row.get("sgid")?.trim().to_string();
                    let name = row.get("name")?.trim().to_string();
                    if sgid.is_empty() || name.is_empty() {
                        None
                    } else {
                        Some(crate::ts::QueryServerGroup { sgid, name })
                    }
                })
                .collect(),
            Err(e) => {
                tracing::debug!(error = %e, "UDP servergrouplist failed");
                Vec::new()
            }
        }
    }

    pub async fn join_channel(&self, cid: u64) -> bool {
        if cid == 0 {
            return false;
        }
        if self.channel_id() == cid {
            return true;
        }
        let clid = self.client_id();
        let Some(c) = self.client_arc().await else {
            return false;
        };
        let cmd = if clid > 0 {
            format!("clientmove clid={clid} cid={cid}")
        } else {
            format!("clientmove cid={cid}")
        };
        match c.exec_command(&cmd, 4000).await {
            Ok(()) => {
                self.channel_id.store(cid, Ordering::SeqCst);
                true
            }
            Err(e) => {
                let msg = e.to_string();
                if msg.contains("770") || msg.to_ascii_lowercase().contains("already") {
                    self.channel_id.store(cid, Ordering::SeqCst);
                    return true;
                }
                tracing::debug!(error = %msg, cid, "join_channel failed");
                false
            }
        }
    }

    pub async fn resolve_channel_id_by_name(&self, name: &str) -> Option<u64> {
        let q = name.trim();
        if q.is_empty() {
            return None;
        }
        if let Some(qc) = self.query.as_ref()
            && let Ok(ch) = qc.resolve_channel(q).await {
                return Some(ch.cid);
            }
        let c = self.client_arc().await?;
        let rows = c
            .exec_command_with_response("channellist", 4000)
            .await
            .ok()?;
        let lower = q.to_ascii_lowercase();
        let mut start: Option<u64> = None;
        let mut contains: Option<u64> = None;
        for row in rows {
            let cid = row
                .get("cid")
                .or_else(|| row.get("channel_id"))
                .and_then(|s| s.parse::<u64>().ok())
                .unwrap_or(0);
            let n = row
                .get("channel_name")
                .or_else(|| row.get("name"))
                .cloned()
                .unwrap_or_default();
            if n.eq_ignore_ascii_case(q) {
                return Some(cid);
            }
            let nl = n.to_ascii_lowercase();
            if start.is_none() && nl.starts_with(&lower) {
                start = Some(cid);
            } else if contains.is_none() && nl.contains(&lower) {
                contains = Some(cid);
            }
        }
        start.or(contains)
    }

    pub fn is_closing(&self) -> bool {
        self.closing.load(Ordering::SeqCst)
    }

    pub async fn poke_client(&self, clid: i32, message: &str) -> Result<()> {
        let client = self.client_arc().await.ok_or(TsError::NotConnected)?;
        tsclient_rs::poke(&client, clid, message)
            .await
            .map_err(|e| TsError::Message(e.to_string()))
    }

    pub async fn move_client(&self, clid: i32, cid: u64) -> Result<()> {
        let mut last_err: Option<String> = None;
        if let Some(q) = self.query() {
            match q.client_move(clid, cid).await {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e),
            }
        }
        if let Some(client) = self.client_arc().await {
            match tsclient_rs::clientMove(&client, clid, cid, "").await {
                Ok(()) => return Ok(()),
                Err(e) => {
                    let msg = e.to_string();
                    if msg.contains("770") || msg.to_ascii_lowercase().contains("already") {
                        return Ok(());
                    }
                    last_err = Some(msg);
                }
            }
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    pub async fn kick_client_with_scope(
        &self,
        clid: i32,
        from_server: bool,
        message: &str,
    ) -> Result<()> {
        let reason_id = if from_server { 5 } else { 4 };
        let kick_reason = if from_server {
            tsclient_rs::KickReason::Server
        } else {
            tsclient_rs::KickReason::Channel
        };
        let mut last_err: Option<String> = None;
        if let Some(q) = self.query() {
            match q.client_kick(clid, reason_id, message).await {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e),
            }
        }
        if let Some(client) = self.client_arc().await {
            match tsclient_rs::clientKick(&client, clid, kick_reason, message).await {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e.to_string()),
            }
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    pub async fn kick_client(&self, clid: i32, message: &str) -> Result<()> {
        self.kick_client_with_scope(clid, true, message).await
    }

    pub async fn ban_target(
        &self,
        clid: Option<i32>,
        uid: Option<&str>,
        duration_secs: u64,
        reason: &str,
    ) -> Result<Option<i64>> {
        let mut last_err: Option<String> = None;
        if let Some(id) = clid {
            if let Some(q) = self.query() {
                match q.ban_client(id, duration_secs, reason).await {
                    Ok(ban_id) => return Ok(ban_id),
                    Err(e) => last_err = Some(e),
                }
            }
            if let Some(client) = self.client_arc().await {
                match tsclient_rs::banClient(&client, id, duration_secs, reason).await {
                    Ok(()) => return Ok(None),
                    Err(e) => last_err = Some(e.to_string()),
                }
            }
        } else if let Some(u) = uid.map(str::trim).filter(|s| !s.is_empty()) {
            if let Some(q) = self.query() {
                match q.ban_add_uid(u, duration_secs, reason).await {
                    Ok(ban_id) => return Ok(ban_id),
                    Err(e) => last_err = Some(e),
                }
            }
            if let Some(client) = self.client_arc().await {
                let cmd = format!(
                    "banadd uid={} time={duration_secs} banreason={}",
                    tsclient_rs::escape(u).0,
                    tsclient_rs::escape(reason).0
                );
                match client.exec_command(&cmd, 10_000).await {
                    Ok(()) => return Ok(None),
                    Err(e) => last_err = Some(e.to_string()),
                }
            }
        } else {
            return Err(TsError::Message("ban target clid or uid required".into()));
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    pub async fn unban(&self, ban_id: i64) -> Result<()> {
        let mut last_err: Option<String> = None;
        if let Some(q) = self.query() {
            match q.ban_del(ban_id).await {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e),
            }
        }
        if let Some(client) = self.client_arc().await {
            match client
                .exec_command(&format!("bandel banid={ban_id}"), 10_000)
                .await
            {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e.to_string()),
            }
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    pub async fn list_bans(&self) -> Result<Vec<crate::ts::QueryBanRow>> {
        let mut last_err: Option<String> = None;
        if let Some(q) = self.query() {
            match q.ban_list().await {
                Ok(rows) => return Ok(rows),
                Err(e) => last_err = Some(e),
            }
        }
        if let Some(client) = self.client_arc().await {
            match client.exec_command_with_response("banlist", 5_000).await {
                Ok(rows) => {
                    let parsed = rows
                        .into_iter()
                        .filter_map(|row| {
                            let ban_id = row.get("banid")?.parse::<i64>().ok()?;
                            (ban_id > 0).then(|| crate::ts::QueryBanRow {
                                ban_id,
                                ip: row.get("ip").cloned().unwrap_or_default(),
                                name: row.get("name").cloned().unwrap_or_default(),
                                uid: row.get("uid").cloned().unwrap_or_default(),
                                last_nickname: row.get("lastnickname").cloned().unwrap_or_default(),
                                created: row
                                    .get("created")
                                    .and_then(|s| s.parse().ok())
                                    .unwrap_or(0),
                                duration: row
                                    .get("duration")
                                    .and_then(|s| s.parse().ok())
                                    .unwrap_or(0),
                                invoker_name: row.get("invokername").cloned().unwrap_or_default(),
                                reason: row.get("reason").cloned().unwrap_or_default(),
                            })
                        })
                        .collect();
                    return Ok(parsed);
                }
                Err(e) => {
                    let msg = e.to_string();
                    if msg.contains("1281") || msg.to_ascii_lowercase().contains("empty result") {
                        return Ok(Vec::new());
                    }
                    last_err = Some(msg);
                }
            }
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    pub async fn modify_server_group(
        &self,
        sgid: i64,
        cldbid: i64,
        clid: Option<i32>,
        add: bool,
    ) -> Result<()> {
        let mut dbid = cldbid;
        if dbid <= 0
            && let Some(id) = clid
        {
            if let Some(q) = self.query()
                && let Ok(resolved) = q.client_db_id_for_clid(id).await
            {
                dbid = resolved;
            }
            if dbid <= 0
                && let Some(client) = self.client_arc().await
                && let Ok(info) = tsclient_rs::getClientInfo(&client, id).await
            {
                dbid = info
                    .get("client_database_id")
                    .or_else(|| info.get("cldbid"))
                    .and_then(|s| s.parse().ok())
                    .unwrap_or(0);
            }
        }
        if dbid <= 0 {
            return Err(TsError::Message(
                "could not resolve client_database_id".into(),
            ));
        }

        let mut last_err: Option<String> = None;
        if let Some(q) = self.query() {
            let res = if add {
                q.server_group_add_client(sgid, dbid).await
            } else {
                q.server_group_del_client(sgid, dbid).await
            };
            match res {
                Ok(()) => return Ok(()),
                Err(e) => last_err = Some(e),
            }
        }
        if let Some(client) = self.client_arc().await {
            let verb = if add {
                "servergroupaddclient"
            } else {
                "servergroupdelclient"
            };
            let cmd = format!("{verb} sgid={sgid} cldbid={dbid}");
            match client.exec_command(&cmd, 10_000).await {
                Ok(()) => return Ok(()),
                Err(e) => {
                    let msg = e.to_string();
                    if add && (msg.contains("2561") || msg.to_ascii_lowercase().contains("duplicate"))
                    {
                        return Ok(());
                    }
                    last_err = Some(msg);
                }
            }
        }
        Err(match last_err {
            Some(e) => TsError::Message(e),
            None => TsError::NotConnected,
        })
    }

    async fn channel_target_id(&self, client: &Client) -> Result<u64> {
        let reported = client.channel_id();
        if reported != 0 {
            self.channel_id.store(reported, Ordering::SeqCst);
            return Ok(reported);
        }
        let stored = self.channel_id();
        if stored != 0 {
            return Ok(stored);
        }
        let all = self.list_clients().await;
        let cid = crate::ts::resolve_own_channel_id(self.client_id(), 0, &all);
        if cid == 0 {
            return Err(TsError::Message("channel id unknown".into()));
        }
        self.channel_id.store(cid, Ordering::SeqCst);
        Ok(cid)
    }
}

fn load_or_create_identity(path: &Path) -> Result<tsclient_rs::Identity> {
    if let Ok(env_id) = std::env::var("TS_IDENTITY") {
        let s = env_id.trim();
        if !s.is_empty() {
            return tsclient_rs::identityFromString(s)
                .map_err(|e| TsError::Message(e.to_string()));
        }
    }
    if let Ok(s) = std::fs::read_to_string(path) {
        let s = s.trim();
        if !s.is_empty() {
            return tsclient_rs::identityFromString(s).map_err(|e| TsError::Message(e.to_string()));
        }
    }
    tracing::info!("generating TeamSpeak identity (level 8)");
    let id = tsclient_rs::generateIdentity(8);
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let _ = std::fs::write(path, id.to_string());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(id)
}

impl TsSession for LiveSession {
    async fn send_text(&self, target: Target, body: &str) -> Result<()> {
        if matches!(target, Target::Server) {
            let chunks = crate::ts::split_channel_text(body);
            for (i, chunk) in chunks.iter().enumerate() {
                if i > 0 {
                    tokio::time::sleep(Duration::from_millis(80)).await;
                }
                let mut last_err: Option<String> = None;
                let mut sent = false;
                if let Some(q) = self.query() {
                    match q.send_server_message(chunk).await {
                        Ok(()) => sent = true,
                        Err(e) => last_err = Some(e),
                    }
                }
                if !sent
                    && let Some(client) = self.client_arc().await
                {
                    let msg = tsclient_rs::escape(chunk).0;
                    let cmd = format!("sendtextmessage targetmode=3 target=1 msg={msg}");
                    match client.exec_command(&cmd, 4000).await {
                        Ok(()) => sent = true,
                        Err(e) => last_err = Some(e.to_string()),
                    }
                }
                if !sent {
                    return Err(match last_err {
                        Some(e) => TsError::Message(e),
                        None => TsError::NotConnected,
                    });
                }
            }
            return Ok(());
        }
        let client = self.client_arc().await.ok_or(TsError::NotConnected)?;
        let (mode, id) = match target {
            Target::Channel => (2, self.channel_target_id(&client).await?),
            Target::Client { id } => (1, id as u64),
            Target::Poke { id } => {
                tsclient_rs::poke(&client, id, body)
                    .await
                    .map_err(|e| TsError::Message(e.to_string()))?;
                return Ok(());
            }
            Target::Server => unreachable!(),
        };
        let chunks = crate::ts::split_channel_text(body);
        for (i, chunk) in chunks.iter().enumerate() {
            if i > 0 {
                tokio::time::sleep(Duration::from_millis(80)).await;
            }
            let msg = tsclient_rs::escape(chunk).0;
            let cmd = format!("sendtextmessage targetmode={mode} target={id} msg={msg}");
            client
                .exec_command(&cmd, 4000)
                .await
                .map_err(|e| TsError::Message(e.to_string()))?;
        }
        Ok(())
    }

    fn subscribe(&self) -> broadcast::Receiver<TsEvent> {
        self.tx.subscribe()
    }

    async fn send_opus(&self, pkt: OpusPacket) -> Result<()> {
        let client = self.client_arc().await.ok_or(TsError::NotConnected)?;
        let whisper = self.whisper_target.lock().expect("whisper").clone();
        if let Some(target) = whisper {
            client.send_voice_whisper(pkt.data, voice_codec(pkt.codec), &target);
        } else {
            client.send_voice(pkt.data, voice_codec(pkt.codec));
        }
        Ok(())
    }

    fn send_opus_now(&self, pkt: OpusPacket) -> Result<()> {
        let client = self.client.blocking_lock().as_ref().cloned();
        let Some(client) = client else {
            return Err(TsError::NotConnected);
        };
        let whisper = self.whisper_target.lock().expect("whisper").clone();
        if let Some(target) = whisper {
            client.send_voice_whisper(pkt.data, voice_codec(pkt.codec), &target);
        } else {
            client.send_voice(pkt.data, voice_codec(pkt.codec));
        }
        Ok(())
    }
}

fn voice_codec(codec: u8) -> i32 {
    if codec == 0 {
        i32::from(CODEC_OPUS_MUSIC)
    } else {
        i32::from(codec)
    }
}

impl LiveSession {
    pub async fn set_nickname(&self, nickname: &str) -> Result<()> {
        let truncated: String = nickname.trim().chars().take(30).collect();
        if truncated.is_empty() {
            return Ok(());
        }
        if let Some(c) = self.client_arc().await {
            let esc = tsclient_rs::escape(&truncated).0;
            let cmd = format!("clientupdate client_nickname={esc}");
            if c.exec_command(&cmd, 3000).await.is_ok() {
                return Ok(());
            }
        }
        if let Some(q) = self.query() {
            return q
                .client_update(&serde_json::json!({ "client_nickname": truncated }))
                .await
                .map_err(TsError::Message);
        }
        Ok(())
    }

    pub async fn set_whisper_target(&self, target: Option<crate::ts::WhisperSpec>) -> Result<()> {
        let converted = target.filter(|s| !s.is_empty()).map(|s| {
            if s.all_clients {
                tsclient_rs::WhisperTarget {
                    group: Some((3, 0, 0)),
                    ..Default::default()
                }
            } else if let Some(sgid) = s.server_group_id {
                tsclient_rs::WhisperTarget {
                    group: Some((0, 0, sgid)),
                    ..Default::default()
                }
            } else {
                tsclient_rs::WhisperTarget {
                    channels: s.channels,
                    clients: s
                        .clients
                        .into_iter()
                        .filter_map(|id| u16::try_from(id).ok())
                        .collect(),
                    group: None,
                }
            }
        });
        let prev = {
            let mut slot = self.whisper_target.lock().expect("whisper");
            std::mem::replace(&mut *slot, converted)
        };
        if let Some(prev_target) = prev
            && self.whisper_target.lock().expect("whisper").is_none()
            && let Some(c) = self.client_arc().await
        {
            c.send_voice_whisper(
                Vec::new(),
                i32::from(crate::ts::CODEC_OPUS_VOICE),
                &prev_target,
            );
        }
        Ok(())
    }
}

impl crate::ts::TsSessionExt for LiveSession {
    fn client_id(&self) -> i32 {
        LiveSession::client_id(self)
    }
    fn is_connected(&self) -> bool {
        LiveSession::is_connected(self)
    }
    fn channel_id(&self) -> u64 {
        LiveSession::channel_id(self)
    }
    async fn list_clients(&self) -> Vec<PresenceClient> {
        LiveSession::list_clients(self).await
    }
    async fn list_clients_result(&self) -> Result<Vec<PresenceClient>> {
        LiveSession::list_clients_result(self).await
    }
    async fn join_channel(&self, cid: u64) -> bool {
        LiveSession::join_channel(self, cid).await
    }
    async fn resolve_channel_id_by_name(&self, name: &str) -> Option<u64> {
        LiveSession::resolve_channel_id_by_name(self, name).await
    }
    async fn groups_for(&self, clid: i32, fallback: Vec<String>) -> Vec<String> {
        LiveSession::groups_for(self, clid, fallback).await
    }
    async fn poke_client(&self, clid: i32, message: &str) -> Result<()> {
        LiveSession::poke_client(self, clid, message).await
    }
    async fn kick_client(&self, clid: i32, message: &str) -> Result<()> {
        LiveSession::kick_client(self, clid, message).await
    }
    async fn set_away(&self, playing: bool) -> Result<()> {
        let Some(query) = self.query() else {
            return Ok(());
        };
        let body = if playing {
            serde_json::json!({ "client_away": 0 })
        } else {
            serde_json::json!({
                "client_away": 1,
                "client_away_message": "Waiting to play"
            })
        };
        query.client_update(&body).await.map_err(TsError::Message)
    }
    async fn set_nickname(&self, nickname: &str) -> Result<()> {
        LiveSession::set_nickname(self, nickname).await
    }
    async fn set_whisper_target(&self, target: Option<crate::ts::WhisperSpec>) -> Result<()> {
        LiveSession::set_whisper_target(self, target).await
    }
}

fn row_to_presence(row: std::collections::HashMap<String, String>) -> Option<PresenceClient> {
    let id = row
        .get("clid")
        .or_else(|| row.get("client_id"))
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    if id == 0 {
        return None;
    }
    let channel_id = row
        .get("cid")
        .or_else(|| row.get("client_channel_id"))
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let client_type = row
        .get("client_type")
        .or_else(|| row.get("type"))
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let nickname = row
        .get("client_nickname")
        .or_else(|| row.get("client_nick"))
        .or_else(|| row.get("nickname"))
        .cloned()
        .unwrap_or_default();
    let uid = row
        .get("client_unique_identifier")
        .cloned()
        .unwrap_or_default();
    let server_groups = row
        .get("client_servergroups")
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
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    Some(PresenceClient {
        id,
        database_id,
        channel_id,
        client_type,
        nickname,
        uid,
        server_groups,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disconnect_clears_live_session_atomics() {
        let session = LiveSession::new(TsConnectConfig {
            host: "127.0.0.1".into(),
            port: 9987,
            nick: "Moneypenny".into(),
            server_password: None,
            default_channel: None,
            identity_path: PathBuf::from("/tmp/mp-test-id.txt"),
            query_host: "127.0.0.1".into(),
            query_port: 10080,
            api_key: String::new(),
        });
        session.connected.store(true, Ordering::SeqCst);
        session.client_id.store(42, Ordering::SeqCst);
        session.channel_id.store(7, Ordering::SeqCst);
        assert!(session.is_connected());

        clear_connection_atomics(&session.connected, &session.client_id, &session.channel_id);
        assert!(!session.is_connected());
        assert_eq!(session.client_id(), 0);
        assert_eq!(session.channel_id(), 0);
    }
}
