// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! `/api/bot` — list/status/settings/live. Multi-bot CRUD stays a stub.

use axum::Json;
use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{Value, json};

use crate::AppState;
use crate::authz::{AdminUser, AuthUser};
use crate::json_song::queued_json;
use mp_music::PlayerState;

pub fn bot_status_json(st: &AppState) -> Value {
    let (connected, playing, paused, current, queue_size, volume, play_mode, elapsed) =
        if let Some(station) = st.station.as_ref() {
            let q = station.queue.lock().expect("queue");
            let state = station.player.get_state();
            (
                station.is_connected(),
                state == PlayerState::Playing,
                state == PlayerState::Paused,
                q.current().map(|s| queued_json(&s)),
                q.size(),
                station.player.get_volume(),
                q.get_mode().as_str().to_string(),
                station.player.get_elapsed(),
            )
        } else {
            (false, false, false, None, 0, 30, "rloop".into(), 0.0)
        };
    json!({
        "id": st.bot_id,
        "name": st.bot_name,
        "connected": connected,
        "playing": playing,
        "paused": paused,
        "currentSong": current,
        "queueSize": queue_size,
        "volume": volume,
        "playMode": play_mode,
        "elapsed": elapsed,
    })
}

pub fn queue_json(st: &AppState) -> Vec<Value> {
    st.station
        .as_ref()
        .map(|s| {
            s.queue
                .lock()
                .expect("queue")
                .list()
                .iter()
                .map(queued_json)
                .collect()
        })
        .unwrap_or_default()
}

pub fn broadcast_state(st: &AppState) {
    let _ = st.ws_tx.send(json!({
        "type": "stateChange",
        "botId": st.bot_id,
        "status": bot_status_json(st),
        "queue": queue_json(st),
    }));
}

fn inactive_bot_status_json(rec: &mp_db::BotInstanceRecord) -> Value {
    json!({
        "id": rec.id,
        "name": rec.name,
        "connected": false,
        "playing": false,
        "paused": false,
        "currentSong": null,
        "queueSize": 0,
        "volume": 30,
        "playMode": "rloop",
        "elapsed": 0.0,
    })
}

pub fn ace_step_settings_from_config(c: &mp_config::BotConfig) -> mp_music::AceStepSettings {
    mp_music::AceStepSettings {
        enabled: c.ace_step_enabled,
        url: c.ace_step_url.clone(),
        auto_fill: c.ace_step_auto_fill,
        timeout_ms: c.ace_step_timeout_ms,
        output_dir: c.ace_step_output_dir.clone(),
        max_files: c.ace_step_max_files,
    }
}

pub async fn list_bots(State(st): State<AppState>, _user: AuthUser) -> Json<Value> {
    let mut bots = vec![bot_status_json(&st)];
    if let Ok(rows) = st.db.profile().list_instances() {
        for rec in rows {
            if rec.id != st.bot_id {
                bots.push(inactive_bot_status_json(&rec));
            }
        }
    }
    Json(json!({ "bots": bots }))
}

pub async fn get_bot(
    State(st): State<AppState>,
    _user: AuthUser,
    Path(id): Path<String>,
) -> Response {
    if id == st.bot_id {
        return Json(bot_status_json(&st)).into_response();
    }
    if let Ok(Some(rec)) = st.db.profile().get_instance(&id) {
        return Json(inactive_bot_status_json(&rec)).into_response();
    }
    (
        StatusCode::NOT_FOUND,
        Json(json!({"error":"Bot not found"})),
    )
        .into_response()
}

pub async fn live(State(st): State<AppState>, _user: AuthUser) -> Json<Value> {
    Json(live_status(&st))
}

pub fn live_status(st: &AppState) -> Value {
    let connected = st.station.as_ref().is_some_and(|s| s.is_connected());
    let (now, queue) = if let Some(station) = st.station.as_ref() {
        let q = station.queue.lock().expect("queue");
        let cur = q.current();
        let now = cur
            .as_ref()
            .map(|s| json!({ "name": s.name, "artist": s.artist }));
        let queue: Vec<Value> = q
            .list()
            .iter()
            .take(100)
            .map(|s| json!({ "name": s.name, "artist": s.artist }))
            .collect();
        (now, queue)
    } else {
        (None, Vec::new())
    };
    let mut feedback = Vec::new();
    feedback.push(if connected {
        "TeamSpeak connected."
    } else {
        "TeamSpeak offline."
    });
    if st.radio.enabled() {
        feedback.push("Radio on.");
    } else {
        feedback.push("Radio off.");
    }
    if let Some(n) = now.as_ref() {
        feedback.push("Playing.");
        let _ = n;
    } else if queue.is_empty() {
        feedback.push("Queue empty — !play or enable radio.");
    } else {
        feedback.push("Queue has tracks waiting.");
    }
    let vc = st.voice.config();
    if st.voice.is_active() {
        feedback.push("Voice loop on.");
    } else if vc.enabled {
        feedback.push("Voice enabled but STT URL empty — loop inactive.");
    } else {
        feedback.push("Voice loop off.");
    }
    if st.rag.as_ref().is_some_and(|r| r.rag_enabled()) {
        feedback.push("Doctrine RAG on.");
    } else {
        feedback.push("Doctrine RAG off.");
    }
    json!({
        "connected": connected,
        "nowPlaying": now,
        "queue": queue,
        "radio": {
            "enabled": st.radio.enabled(),
            "activeProfile": st.radio.config().active_profile,
            "nextBumperHint": st.radio.status().songs_until_bumper.map(|n| {
                if n == 0 { "due next".into() } else { format!("in {n}") }
            }).unwrap_or_default(),
            "cuePending": st.radio.status().cue_pending,
        },
        "voice": {
            "enabled": st.voice.config().enabled,
            "duckOnSpeech": st.voice.config().duck_music_on_speech,
            "active": st.voice.is_active(),
        },
        "rag": { "enabled": st.rag.as_ref().is_some_and(|r| r.rag_enabled()) },
        "feedback": feedback,
        "scope": {
            "serverLabel": "",
            "channelHint": null,
            "channelPinned": false,
        }
    })
}

pub async fn settings_get(State(st): State<AppState>, _admin: AdminUser) -> Json<Value> {
    let (llm_enabled, llm_url, llm_model) = st.brain.llm_snapshot().await;
    let (llm_system_prompt, llm_temperature) = st.brain.llm_form_snapshot().await;
    let c = st.read_config().clone();
    Json(json!({
        "idleTimeoutMinutes": 0,
        "llmEnabled": llm_enabled,
        "llmUrl": llm_url,
        "llmModel": llm_model,
        "llmFallbackUrl": c.llm_fallback_url,
        "llmFallbackModel": c.llm_fallback_model,
        "llmDelegateUrl": c.llm_delegate_url,
        "llmDelegateModel": c.llm_delegate_model,
        "llmSystemPrompt": llm_system_prompt,
        "llmSystemPromptDefault": mp_brain::DEFAULT_SYSTEM_PROMPT,
        "llmTemperature": llm_temperature,
        "roastEnabled": st.roast.config().enabled,
        "roastMinPresent": st.roast.config().min_present,
        "roastCooldownMinutes": st.roast.config().cooldown_minutes,
        "roastMinScore": st.roast.config().min_score,
        "youtubeSaveEnabled": st.station.as_ref().is_some_and(|s| s.youtube_save_enabled()),
        "musicOpusBitrateKbps": c.music_opus_bitrate_kbps,
        "musicBlockedGenres": c.music_blocked_genres,
        "autoFollowEnabled": st.follow.enabled(),
        "autoFollowCooldownSec": st.follow.cooldown_sec(),
        "scOrgStatusUrl": st.sc_org.url(),
        "scOrgName": st.sc_org.name(),
        "ragEnabled": st.rag.as_ref().map(|r| r.rag_enabled()).unwrap_or(c.rag_enabled),
        "ragTopK": st.rag.as_ref().map(|r| r.top_k() as u32).unwrap_or(c.rag_top_k),
        "memoryEnabled": st.rag.as_ref().map(|r| r.memory_enabled()).unwrap_or(c.memory_enabled),
        "kgEnabled": st.rag.as_ref().map(|r| r.kg_enabled()).unwrap_or(c.kg_enabled),
        "mempalaceEnabled": st.rag.as_ref().is_some_and(|r| r.mempalace_enabled()),
        "mempalaceUrl": c.mempalace_url,
        "rerankerUrl": c.reranker_url,
        "rerankerModel": c.reranker_model,
        "claimCheckEnabled": c.claim_check_enabled,
        "playbooksEnabled": c.playbooks_enabled,
        "doctrineWatchEnabled": c.doctrine_watch_enabled,
        "aceStepEnabled": c.ace_step_enabled,
        "aceStepUrl": c.ace_step_url,
        "aceStepAutoFill": c.ace_step_auto_fill,
        "aceStepTimeoutMs": c.ace_step_timeout_ms,
        "aceStepOutputDir": c.ace_step_output_dir,
        "aceStepMaxFiles": c.ace_step_max_files,
        "fileDropEnabled": c.file_drop_enabled,
        "fileDropPollSec": c.file_drop_poll_sec,
        "rightsEnabled": c.rights_enabled,
        "adminGroups": c.admin_groups,
        "rights": c.rights,
        "streamBridgeUrl": c.stream_bridge_url,
        "pokeCommandsEnabled": c.poke_commands_enabled,
        "pokeCommandsPerMinute": 12,
        "trustProxy": c.trust_proxy,
        "trustProxyHops": c.trust_proxy_hops,
        "scope": { "channelHint": "", "serverLabel": "", "virtualServerId": "" },
        "harnessIntentAllowDangerous": st.harness_allow_dangerous.load(std::sync::atomic::Ordering::SeqCst),
        "recordingsEnabled": st.recordings_enabled.load(std::sync::atomic::Ordering::SeqCst),
        "voice": serde_json::to_value(st.voice.config()).unwrap_or_else(|_| json!({})),
        "radio": serde_json::to_value(st.radio.config()).unwrap_or_else(|_| json!({})),
        "vectorDbUrl": c.vector_db_url,
        "embeddingUrl": c.embedding_url,
        "embeddingModel": c.embedding_model,
        "ragCollection": c.rag_collection,
    }))
}

pub async fn settings_post(
    State(st): State<AppState>,
    _admin: AdminUser,
    Json(body): Json<Value>,
) -> Json<Value> {
    if let Some(kbps) = body.get("musicOpusBitrateKbps").and_then(|v| v.as_i64())
        && let Some(station) = st.station.as_ref() {
            station.player.set_bitrate_kbps(kbps as i32);
        }
    if let Some(on) = body.get("autoFollowEnabled").and_then(|v| v.as_bool()) {
        st.follow.set_enabled(on);
    }
    if let Some(n) = body.get("autoFollowCooldownSec").and_then(|v| v.as_u64()) {
        st.follow.set_cooldown_sec(n);
    }
    if let Some(s) = body.get("scOrgStatusUrl").and_then(|v| v.as_str()) {
        match crate::sc_org::normalize_sc_org_base_url(s) {
            Ok(u) => st.sc_org.set_url(u),
            Err(msg) => {
                return Json(json!({ "ok": false, "error": msg, "code": "VALIDATION_ERROR" }));
            }
        }
    }
    if let Some(s) = body.get("scOrgName").and_then(|v| v.as_str()) {
        st.sc_org.set_name(s.trim().to_string());
    }
    if let Some(on) = body.get("youtubeSaveEnabled").and_then(|v| v.as_bool())
        && let Some(station) = st.station.as_ref() {
            station.set_youtube_save_enabled(on);
        }
    if let Some(rag) = st.rag.as_ref()
        && let Some(v) = body.get("mempalaceEnabled").and_then(|v| v.as_bool()) {
            rag.set_mempalace_enabled(v);
        }
    if let Some(v) = body.get("rights")
        && !v.is_null() && mp_rights::parse_rights_config(v).is_none() {
            return Json(json!({
                "ok": false,
                "error": "rights JSON is invalid",
                "code": "VALIDATION_ERROR"
            }));
        }
    if body.get("llmEnabled").is_some()
        || body.get("llmUrl").is_some()
        || body.get("llmModel").is_some()
        || body.get("llmSystemPrompt").is_some()
        || body.get("llmTemperature").is_some()
        || body.get("llmFallbackUrl").is_some()
        || body.get("llmFallbackModel").is_some()
        || body.get("llmDelegateUrl").is_some()
        || body.get("llmDelegateModel").is_some()
    {
        st.brain
            .update_llm(
                body.get("llmEnabled").and_then(|v| v.as_bool()),
                body.get("llmUrl")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmModel")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmSystemPrompt")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmTemperature")
                    .and_then(|v| v.as_f64())
                    .map(|n| n as f32),
                body.get("llmFallbackUrl")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmFallbackModel")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmDelegateUrl")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                body.get("llmDelegateModel")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
            )
            .await;
    }
    if let Some(rag) = st.rag.as_ref() {
        if let Some(v) = body.get("ragEnabled").and_then(|v| v.as_bool()) {
            rag.set_rag_enabled(v);
        }
        if let Some(v) = body.get("memoryEnabled").and_then(|v| v.as_bool()) {
            rag.set_memory_enabled(v);
        }
        if let Some(v) = body.get("kgEnabled").and_then(|v| v.as_bool()) {
            rag.set_kg_enabled(v);
        }
        if let Some(v) = body.get("ragTopK").and_then(|v| v.as_u64()) {
            rag.set_top_k(v as usize);
        }
        if let Some(v) = body.get("claimCheckEnabled").and_then(|v| v.as_bool()) {
            rag.set_claim_check_enabled(v);
        }
        if let Some(v) = body.get("playbooksEnabled").and_then(|v| v.as_bool()) {
            rag.set_playbooks_enabled(v);
        }
        if body.get("rerankerUrl").is_some() || body.get("rerankerModel").is_some() {
            let cfg = st.read_config();
            let url = body
                .get("rerankerUrl")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .unwrap_or_else(|| cfg.reranker_url.clone());
            let model = body
                .get("rerankerModel")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| cfg.reranker_model.clone());
            if url.is_empty() {
                rag.retrieval.set_reranker(None);
            } else {
                rag.retrieval
                    .set_reranker(Some(mp_rag::RerankerClient::new(url, model, 30_000)));
            }
        }
    }
    if let Some(v) = body.get("voice") {
        match patch_voice(&st.voice.config(), v) {
            Ok(next) => {
                st.radio
                    .set_tts(next.tts_url.clone(), next.tts_voice.clone());
                st.voice.apply(next);
            }
            Err(msg) => {
                return Json(json!({ "ok": false, "error": msg, "code": "VALIDATION_ERROR" }));
            }
        }
    }
    if let Some(v) = body.get("radio") {
        match patch_radio(&st.radio.config(), v) {
            Ok(next) => {
                let on = next.enabled;
                st.radio.apply(next);
                if on {
                    let _ = st.radio.program_active();
                }
            }
            Err(msg) => {
                return Json(json!({ "ok": false, "error": msg, "code": "VALIDATION_ERROR" }));
            }
        }
    }
    if body.get("roastEnabled").is_some()
        || body.get("roastMinPresent").is_some()
        || body.get("roastCooldownMinutes").is_some()
        || body.get("roastMinScore").is_some()
    {
        let mut next = st.roast.config();
        if let Some(b) = body.get("roastEnabled") {
            match b.as_bool() {
                Some(v) => next.enabled = v,
                None => {
                    return Json(
                        json!({ "ok": false, "error": "roastEnabled must be a boolean", "code": "VALIDATION_ERROR" }),
                    );
                }
            }
        }
        if let Some(n) = body.get("roastMinPresent") {
            match n.as_u64() {
                Some(v) => next.min_present = v.max(1) as u32,
                None => {
                    return Json(
                        json!({ "ok": false, "error": "roastMinPresent must be a number", "code": "VALIDATION_ERROR" }),
                    );
                }
            }
        }
        if let Some(n) = body.get("roastCooldownMinutes") {
            match n.as_u64() {
                Some(v) => next.cooldown_minutes = v as u32,
                None => {
                    return Json(
                        json!({ "ok": false, "error": "roastCooldownMinutes must be a number", "code": "VALIDATION_ERROR" }),
                    );
                }
            }
        }
        if let Some(n) = body.get("roastMinScore") {
            match n.as_i64() {
                Some(v) => next.min_score = v.clamp(0, 10),
                None => {
                    return Json(
                        json!({ "ok": false, "error": "roastMinScore must be a number", "code": "VALIDATION_ERROR" }),
                    );
                }
            }
        }
        st.roast.apply(next);
    }
    if let Some(v) = body.get("recordingsEnabled").and_then(|x| x.as_bool()) {
        st.recordings_enabled
            .store(v, std::sync::atomic::Ordering::SeqCst);
    }
    if let Some(v) = body
        .get("harnessIntentAllowDangerous")
        .and_then(|x| x.as_bool())
    {
        st.harness_allow_dangerous
            .store(v, std::sync::atomic::Ordering::SeqCst);
    }
    if let Err(msg) = sync_saved_config(&st, &body) {
        return Json(json!({ "ok": false, "error": msg, "code": "VALIDATION_ERROR" }));
    }
    if (body.get("aceStepEnabled").is_some()
        || body.get("aceStepUrl").is_some()
        || body.get("aceStepAutoFill").is_some()
        || body.get("aceStepTimeoutMs").is_some()
        || body.get("aceStepOutputDir").is_some()
        || body.get("aceStepMaxFiles").is_some())
        && let Some(station) = st.station.as_ref()
    {
        let cfg = st.read_config();
        station
            .ace_step
            .apply_settings(ace_step_settings_from_config(&cfg));
    }
    if body.get("rights").is_some()
        || body.get("rightsEnabled").is_some()
        || body.get("adminGroups").is_some()
    {
        reload_rights(&st);
    }
    if let Err(e) = persist_settings(&st, &body) {
        tracing::error!(error = %e, path = %st.config_path.display(), "config.json write failed");
        return Json(json!({
            "ok": false,
            "error": format!("failed to write config.json: {e}"),
            "code": "CONFIG_WRITE"
        }));
    }
    Json(json!({ "ok": true }))
}

fn persist_settings(st: &AppState, body: &Value) -> Result<(), String> {
    if st.config_path.as_os_str().is_empty() {
        return Ok(());
    }
    let mut patch = serde_json::Map::new();
    const KEYS: &[&str] = &[
        "llmEnabled",
        "llmUrl",
        "llmModel",
        "llmFallbackUrl",
        "llmFallbackModel",
        "llmDelegateUrl",
        "llmDelegateModel",
        "llmSystemPrompt",
        "llmTemperature",
        "embeddingUrl",
        "embeddingModel",
        "vectorDbUrl",
        "ragCollection",
        "ragEnabled",
        "ragTopK",
        "memoryEnabled",
        "kgEnabled",
        "rerankerUrl",
        "rerankerModel",
        "claimCheckEnabled",
        "playbooksEnabled",
        "doctrineWatchEnabled",
        "aceStepEnabled",
        "aceStepUrl",
        "aceStepAutoFill",
        "aceStepTimeoutMs",
        "aceStepOutputDir",
        "aceStepMaxFiles",
        "roastEnabled",
        "roastMinPresent",
        "roastCooldownMinutes",
        "roastMinScore",
        "musicOpusBitrateKbps",
        "musicBlockedGenres",
        "autoFollowEnabled",
        "autoFollowCooldownSec",
        "scOrgStatusUrl",
        "scOrgName",
        "youtubeSaveEnabled",
        "mempalaceEnabled",
        "mempalaceUrl",
        "streamBridgeUrl",
        "recordingsEnabled",
        "harnessIntentAllowDangerous",
        "rightsEnabled",
        "adminGroups",
        "rights",
        "pokeCommandsEnabled",
        "fileDropEnabled",
        "fileDropPollSec",
        "trustProxy",
        "trustProxyHops",
    ];
    for k in KEYS {
        if let Some(v) = body.get(*k) {
            patch.insert((*k).to_string(), v.clone());
        }
    }
    if let Some(obj) = body.as_object() {
        let skipped: Vec<&str> = obj
            .keys()
            .map(String::as_str)
            .filter(|k| !KEYS.contains(k) && *k != "voice" && *k != "radio")
            .collect();
        if !skipped.is_empty() {
            tracing::warn!(keys = ?skipped, "settings save ignored unknown keys");
        }
    }
    if body.get("voice").is_some() {
        patch.insert(
            "voice".into(),
            serde_json::to_value(st.voice.config()).unwrap_or_else(|_| json!({})),
        );
    }
    if body.get("radio").is_some() {
        patch.insert(
            "radio".into(),
            serde_json::to_value(st.radio.config()).unwrap_or_else(|_| json!({})),
        );
    }
    if patch.is_empty() {
        return Ok(());
    }
    mp_config::save_config_merge(&st.config_path, &Value::Object(patch)).map_err(|e| e.to_string())
}

fn patch_radio(prev: &mp_config::RadioConfig, v: &Value) -> Result<mp_config::RadioConfig, String> {
    if !v.is_object() {
        return Err("radio must be an object".into());
    }
    let mut base = serde_json::to_value(prev).map_err(|e| e.to_string())?;
    mp_config::merge_json_objects(&mut base, v);
    let mut next: mp_config::RadioConfig =
        serde_json::from_value(base).map_err(|e| format!("radio: {e}"))?;
    if next.active_profile.trim().is_empty() {
        next.active_profile = prev.active_profile.clone();
    }
    if next.speech_volume_pct > 100 {
        return Err("radio.speechVolumePct must be 0–100".into());
    }
    Ok(next)
}

/// Copy the fields Settings posted onto the live config snapshot.
/// A persona-only body writes only the prompt. Embedding clients stay on the
/// process that booted them; the saved URL is what the next start loads.
fn sync_saved_config(st: &AppState, body: &Value) -> Result<(), String> {
    let mut cfg = st.config.write().unwrap_or_else(|e| e.into_inner());
    fn text<'a>(body: &'a Value, key: &str) -> Option<&'a str> {
        body.get(key).and_then(|v| v.as_str())
    }
    if let Some(s) = text(body, "llmUrl") {
        cfg.llm_url = s.to_string();
    }
    if let Some(s) = text(body, "llmModel") {
        cfg.llm_model = s.to_string();
    }
    if let Some(s) = text(body, "llmFallbackUrl") {
        cfg.llm_fallback_url = s.to_string();
    }
    if let Some(s) = text(body, "llmFallbackModel") {
        cfg.llm_fallback_model = s.to_string();
    }
    if let Some(s) = text(body, "llmDelegateUrl") {
        cfg.llm_delegate_url = s.to_string();
    }
    if let Some(s) = text(body, "llmDelegateModel") {
        cfg.llm_delegate_model = s.to_string();
    }
    if let Some(s) = text(body, "llmSystemPrompt") {
        cfg.llm_system_prompt = s.to_string();
    }
    if let Some(n) = body.get("llmTemperature").and_then(|v| v.as_f64()) {
        cfg.llm_temperature = n as f32;
    }
    if let Some(b) = body.get("llmEnabled").and_then(|v| v.as_bool()) {
        cfg.llm_enabled = b;
    }
    if let Some(s) = text(body, "embeddingUrl") {
        cfg.embedding_url = s.to_string();
    }
    if let Some(s) = text(body, "embeddingModel") {
        cfg.embedding_model = s.to_string();
    }
    if let Some(s) = text(body, "vectorDbUrl") {
        cfg.vector_db_url = s.to_string();
    }
    if let Some(s) = text(body, "ragCollection") {
        cfg.rag_collection = s.to_string();
    }
    if let Some(s) = text(body, "mempalaceUrl") {
        cfg.mempalace_url = s.to_string();
    }
    if let Some(s) = text(body, "streamBridgeUrl") {
        cfg.stream_bridge_url = s.to_string();
    }
    if let Some(s) = text(body, "rerankerUrl") {
        cfg.reranker_url = s.trim().to_string();
    }
    if let Some(s) = text(body, "rerankerModel") {
        let t = s.trim();
        if !t.is_empty() {
            cfg.reranker_model = t.to_string();
        }
    }
    if let Some(b) = body.get("claimCheckEnabled").and_then(|v| v.as_bool()) {
        cfg.claim_check_enabled = b;
    }
    if let Some(b) = body.get("playbooksEnabled").and_then(|v| v.as_bool()) {
        cfg.playbooks_enabled = b;
    }
    if let Some(b) = body.get("doctrineWatchEnabled").and_then(|v| v.as_bool()) {
        cfg.doctrine_watch_enabled = b;
    }
    if let Some(b) = body.get("aceStepEnabled").and_then(|v| v.as_bool()) {
        cfg.ace_step_enabled = b;
    }
    if let Some(s) = text(body, "aceStepUrl") {
        let trimmed = s.trim();
        if !trimmed.is_empty() {
            mp_music::validate_base_url(trimmed)?;
        }
        cfg.ace_step_url = trimmed.to_string();
    }
    if let Some(b) = body.get("aceStepAutoFill").and_then(|v| v.as_bool()) {
        cfg.ace_step_auto_fill = b;
    }
    if let Some(n) = body.get("aceStepTimeoutMs").and_then(|v| v.as_u64()) {
        cfg.ace_step_timeout_ms = n.clamp(10_000, 900_000);
    }
    if let Some(s) = text(body, "aceStepOutputDir") {
        let clean = s.trim();
        let chosen = if clean.is_empty() {
            "generated/ace-step"
        } else {
            clean
        };
        mp_music::safe_output_dir(std::path::Path::new("."), chosen)?;
        cfg.ace_step_output_dir = chosen.to_string();
    }
    if let Some(n) = body.get("aceStepMaxFiles").and_then(|v| v.as_u64()) {
        cfg.ace_step_max_files = (n as usize).min(500);
    }
    if let Some(b) = body.get("mempalaceEnabled").and_then(|v| v.as_bool()) {
        cfg.mempalace_enabled = b;
    }
    if let Some(b) = body.get("ragEnabled").and_then(|v| v.as_bool()) {
        cfg.rag_enabled = b;
    }
    if let Some(b) = body.get("memoryEnabled").and_then(|v| v.as_bool()) {
        cfg.memory_enabled = b;
    }
    if let Some(b) = body.get("kgEnabled").and_then(|v| v.as_bool()) {
        cfg.kg_enabled = b;
    }
    if let Some(n) = body.get("ragTopK").and_then(|v| v.as_u64()) {
        cfg.rag_top_k = n as u32;
    }
    if let Some(b) = body.get("rightsEnabled").and_then(|v| v.as_bool()) {
        cfg.rights_enabled = b;
    }
    if let Some(v) = body.get("rights") {
        cfg.rights = if v.is_null() { None } else { Some(v.clone()) };
    }
    if let Some(arr) = body.get("adminGroups") {
        let arr = arr
            .as_array()
            .ok_or_else(|| "adminGroups must be an array".to_string())?;
        cfg.admin_groups = arr
            .iter()
            .map(|n| {
                n.as_i64()
                    .map(|i| i as i32)
                    .ok_or_else(|| "adminGroups must be integers".to_string())
            })
            .collect::<Result<Vec<_>, _>>()?;
    }
    if let Some(arr) = body.get("musicBlockedGenres") {
        let arr = arr
            .as_array()
            .ok_or_else(|| "musicBlockedGenres must be an array".to_string())?;
        cfg.music_blocked_genres = arr
            .iter()
            .map(|s| {
                s.as_str()
                    .map(str::to_string)
                    .ok_or_else(|| "musicBlockedGenres must be strings".to_string())
            })
            .collect::<Result<Vec<_>, _>>()?;
    }
    if let Some(b) = body.get("pokeCommandsEnabled").and_then(|v| v.as_bool()) {
        cfg.poke_commands_enabled = b;
    }
    if let Some(b) = body.get("fileDropEnabled").and_then(|v| v.as_bool()) {
        cfg.file_drop_enabled = b;
    }
    if let Some(n) = body.get("fileDropPollSec").and_then(|v| v.as_u64()) {
        cfg.file_drop_poll_sec = n.max(5);
    }
    if let Some(b) = body.get("trustProxy").and_then(|v| v.as_bool()) {
        cfg.trust_proxy = b;
    }
    if let Some(n) = body.get("trustProxyHops").and_then(|v| v.as_u64()) {
        cfg.trust_proxy_hops = n.min(5) as u32;
    }
    if let Some(n) = body.get("musicOpusBitrateKbps").and_then(|v| v.as_u64()) {
        cfg.music_opus_bitrate_kbps = n as u32;
    }
    if let Some(b) = body.get("youtubeSaveEnabled").and_then(|v| v.as_bool()) {
        cfg.youtube_save_enabled = b;
    }
    if let Some(b) = body.get("recordingsEnabled").and_then(|v| v.as_bool()) {
        cfg.recordings_enabled = b;
    }
    if let Some(b) = body
        .get("harnessIntentAllowDangerous")
        .and_then(|v| v.as_bool())
    {
        cfg.harness_intent_allow_dangerous = b;
    }
    if let Some(s) = text(body, "scOrgStatusUrl") {
        cfg.sc_org_status_url = s.to_string();
    }
    if let Some(s) = text(body, "scOrgName") {
        cfg.sc_org_name = s.to_string();
    }
    if let Some(b) = body.get("autoFollowEnabled").and_then(|v| v.as_bool()) {
        cfg.auto_follow_enabled = b;
    }
    if let Some(n) = body.get("autoFollowCooldownSec").and_then(|v| v.as_u64()) {
        cfg.auto_follow_cooldown_sec = n;
    }
    if body.get("voice").is_some() {
        cfg.voice = st.voice.config();
    }
    if body.get("radio").is_some() {
        cfg.radio = st.radio.config();
    }
    Ok(())
}

fn reload_rights(st: &AppState) {
    let Some(engine) = st.rights.as_ref() else {
        return;
    };
    let cfg = st.read_config();
    if !cfg.rights_enabled {
        return;
    }
    let next = if let Some(v) = cfg.rights.as_ref() {
        match mp_rights::parse_rights_config(v) {
            Some(parsed) => parsed,
            None => return,
        }
    } else {
        mp_control::legacy_rights_config(&cfg.admin_groups)
    };
    drop(cfg);
    engine.reload(next);
}

fn patch_voice(prev: &mp_config::VoiceConfig, v: &Value) -> Result<mp_config::VoiceConfig, String> {
    if !v.is_object() {
        return Err("voice must be an object".into());
    }
    let mut next = prev.clone();
    if let Some(b) = v.get("enabled") {
        next.enabled = b
            .as_bool()
            .ok_or_else(|| "voice.enabled must be a boolean".to_string())?;
    }
    if let Some(b) = v.get("respondWithVoice") {
        next.respond_with_voice = b
            .as_bool()
            .ok_or_else(|| "voice.respondWithVoice must be a boolean".to_string())?;
    }
    fn req_str(v: &Value, key: &str) -> Result<Option<String>, String> {
        match v.get(key) {
            None => Ok(None),
            Some(val) => val
                .as_str()
                .map(|s| Some(s.to_string()))
                .ok_or_else(|| format!("voice.{key} must be a string")),
        }
    }
    if let Some(s) = req_str(v, "sttUrl")? {
        next.stt_url = s;
    }
    if let Some(s) = req_str(v, "ttsUrl")? {
        next.tts_url = s;
    }
    if let Some(s) = req_str(v, "ttsVoice")? {
        next.tts_voice = s;
    }
    if let Some(s) = req_str(v, "watchword")? {
        next.watchword = s;
    }
    if let Some(s) = req_str(v, "vadBackend")? {
        let lower = s.trim().to_ascii_lowercase();
        if lower != "energy" && lower != "silero" {
            return Err("voice.vadBackend must be 'energy' or 'silero'".into());
        }
        next.vad_backend = lower;
    }
    if let Some(s) = req_str(v, "vadUrl")? {
        next.vad_url = s.trim().to_string();
    }
    if let Some(b) = v.get("streamingStt") {
        next.streaming_stt = b
            .as_bool()
            .ok_or_else(|| "voice.streamingStt must be a boolean".to_string())?;
    }
    if let Some(b) = v.get("requireWatchword") {
        next.require_watchword = b
            .as_bool()
            .ok_or_else(|| "voice.requireWatchword must be a boolean".to_string())?;
    }
    if let Some(b) = v.get("duckMusicOnSpeech") {
        next.duck_music_on_speech = b
            .as_bool()
            .ok_or_else(|| "voice.duckMusicOnSpeech must be a boolean".to_string())?;
    }
    if let Some(n) = v.get("duckMusicVolume") {
        let n = n
            .as_f64()
            .ok_or_else(|| "voice.duckMusicVolume must be a number 0–100".to_string())?;
        if !(0.0..=100.0).contains(&n) {
            return Err("voice.duckMusicVolume must be a number 0–100".into());
        }
        next.duck_music_volume = n as u32;
    }
    if let Some(n) = v.get("listenWindowMs") {
        let n = n
            .as_u64()
            .ok_or_else(|| "voice.listenWindowMs must be 5000–60000".to_string())?;
        if !(5000..=60_000).contains(&n) {
            return Err("voice.listenWindowMs must be 5000–60000".into());
        }
        next.listen_window_ms = n;
    }
    if let Some(n) = v.get("energyThreshold") {
        next.energy_threshold = n
            .as_f64()
            .ok_or_else(|| "voice.energyThreshold must be a number".to_string())?;
    }
    if let Some(b) = v.get("karaokeMode") {
        next.karaoke_mode = b
            .as_bool()
            .ok_or_else(|| "voice.karaokeMode must be a boolean".to_string())?;
    }
    if let Some(b) = v.get("textWakeFallback") {
        next.text_wake_fallback = b
            .as_bool()
            .ok_or_else(|| "voice.textWakeFallback must be a boolean".to_string())?;
    }
    Ok(next)
}

pub async fn ace_step_status(State(st): State<AppState>, _admin: AdminUser) -> Json<Value> {
    let settings = ace_step_settings_from_config(&st.read_config());
    if let Some(station) = st.station.as_ref() {
        Json(station.ace_step.status(&settings).await.to_json())
    } else {
        let rt = mp_music::AceStepRuntime::new();
        Json(rt.status(&settings).await.to_json())
    }
}

pub async fn ace_step_generate(
    State(st): State<AppState>,
    admin: AdminUser,
    Json(body): Json<Value>,
) -> Response {
    let Some(station) = st.station.as_ref() else {
        return (
            StatusCode::CONFLICT,
            Json(json!({"error":"No bot instance available","code":"NO_BOT"})),
        )
            .into_response();
    };
    let prompt = body
        .get("prompt")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if prompt.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"prompt is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    }
    if prompt.chars().count() > 500 {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"prompt too long (max 500)","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    }
    let dur = body
        .get("durationSec")
        .or_else(|| body.get("duration_sec"))
        .and_then(|v| v.as_u64());
    let raw_args = if let Some(d) = dur {
        format!("{prompt} --dur {d}")
    } else {
        prompt.to_string()
    };
    let invoker = format!("web:{}", admin.0.username);
    let settings = ace_step_settings_from_config(&st.read_config());
    match station
        .ace_step
        .generate_and_queue(&settings, station, &raw_args, &invoker)
        .await
    {
        Ok(generated) => {
            broadcast_state(&st);
            Json(json!({
                "ok": true,
                "message": format!("Generated and queued: {}", generated.title),
                "jobId": generated.job_id,
                "trackId": generated.track_id,
                "title": generated.title,
            }))
            .into_response()
        }
        Err(msg) => {
            let lower = msg.to_ascii_lowercase();
            let status = if lower.contains("rate limit") {
                StatusCode::TOO_MANY_REQUESTS
            } else if lower.contains("already running") {
                StatusCode::CONFLICT
            } else {
                StatusCode::BAD_GATEWAY
            };
            (status, Json(json!({ "ok": false, "message": msg, "error": msg }))).into_response()
        }
    }
}

pub async fn start_bot(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    if id == st.bot_id {
        return Json(json!({
            "ok": true,
            "success": true,
            "code": "ALREADY_MANAGED",
            "message": "already managed by TS6_HOST"
        }))
        .into_response();
    }
    if st.db.profile().get_instance(&id).ok().flatten().is_some() {
        return Json(json!({
            "ok": true,
            "success": true,
            "code": "STORED_INSTANCE",
            "message": "bot profile saved; primary process connects to BOT_ID"
        }))
        .into_response();
    }
    (
        StatusCode::NOT_FOUND,
        Json(json!({"error":"Bot not found"})),
    )
        .into_response()
}

pub async fn stop_bot(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    if id == st.bot_id {
        if let Some(station) = st.station.as_ref() {
            station.player.stop();
            station.queue.lock().expect("queue").clear();
        }
        broadcast_state(&st);
        return Json(json!({
            "ok": true,
            "success": true,
            "message": "Playback stopped and queue cleared."
        }))
        .into_response();
    }
    if st.db.profile().get_instance(&id).ok().flatten().is_some() {
        return Json(json!({ "ok": true, "success": true })).into_response();
    }
    (
        StatusCode::NOT_FOUND,
        Json(json!({"error":"Bot not found"})),
    )
        .into_response()
}

pub async fn bot_config(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    if let Ok(Some(rec)) = st.db.profile().get_instance(&id) {
        return Json(json!({
            "id": rec.id,
            "name": rec.name,
            "serverAddress": rec.server_address,
            "serverPort": rec.server_port,
            "nickname": rec.nickname,
            "defaultChannel": rec.default_channel,
            "channelPassword": "",
            "serverPassword": "",
            "autoStart": rec.auto_start,
            "serverProtocol": if rec.server_protocol.is_empty() { "ts6" } else { rec.server_protocol.as_str() },
        }))
        .into_response();
    }
    if id != st.bot_id {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({"error":"Bot config not found"})),
        )
            .into_response();
    }
    Json(json!({
        "id": st.bot_id,
        "name": st.bot_name,
        "serverAddress": std::env::var("TS6_HOST").unwrap_or_default(),
        "serverPort": std::env::var("TS6_PORT").ok().and_then(|s| s.parse::<u16>().ok()).unwrap_or(9987),
        "nickname": st.bot_name,
        "defaultChannel": std::env::var("DEFAULT_CHANNEL").unwrap_or_default(),
        "channelPassword": "",
        "serverPassword": "",
        "autoStart": true,
        "serverProtocol": "ts6",
    }))
    .into_response()
}

pub async fn create_bot(
    State(st): State<AppState>,
    _admin: AdminUser,
    Json(body): Json<Value>,
) -> Response {
    let name = body
        .get("name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let server_address = body
        .get("serverAddress")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let nickname = body
        .get("nickname")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if name.is_empty() || server_address.is_empty() || nickname.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"name, serverAddress, and nickname are required"})),
        )
            .into_response();
    }
    let server_port = body
        .get("serverPort")
        .and_then(|v| v.as_u64())
        .and_then(|n| u16::try_from(n).ok())
        .filter(|p| *p > 0)
        .unwrap_or(9987);
    let input = mp_db::BotInstanceInput {
        id: None,
        name: name.to_string(),
        server_address: server_address.to_string(),
        server_port,
        nickname: nickname.to_string(),
        default_channel: body
            .get("defaultChannel")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string(),
        channel_password: body
            .get("channelPassword")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        server_password: body
            .get("serverPassword")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        auto_start: body
            .get("autoStart")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        server_protocol: "ts6".into(),
    };
    match st.db.profile().create_instance(&input) {
        Ok(rec) => (StatusCode::CREATED, Json(inactive_bot_status_json(&rec))).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string(), "code":"INTERNAL_ERROR"})),
        )
            .into_response(),
    }
}

pub async fn update_bot(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    let exists = st.db.profile().get_instance(&id).ok().flatten().is_some();
    if !exists && id == st.bot_id {
        let seed = mp_db::BotInstanceInput {
            id: Some(st.bot_id.clone()),
            name: st.bot_name.clone(),
            server_address: std::env::var("TS6_HOST").unwrap_or_default(),
            server_port: std::env::var("TS6_PORT")
                .ok()
                .and_then(|s| s.parse::<u16>().ok())
                .unwrap_or(9987),
            nickname: st.bot_name.clone(),
            default_channel: std::env::var("DEFAULT_CHANNEL").unwrap_or_default(),
            channel_password: String::new(),
            server_password: String::new(),
            auto_start: true,
            server_protocol: "ts6".into(),
        };
        let _ = st.db.profile().create_instance(&seed);
    } else if !exists {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({"error":"Bot not found"})),
        )
            .into_response();
    }
    let str_opt = |k: &str| {
        body.get(k)
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
    };
    let patch = mp_db::BotInstancePatch {
        name: str_opt("name").filter(|s| !s.trim().is_empty()),
        server_address: str_opt("serverAddress").filter(|s| !s.trim().is_empty()),
        server_port: body
            .get("serverPort")
            .and_then(|v| v.as_u64())
            .and_then(|n| u16::try_from(n).ok())
            .filter(|p| *p > 0),
        nickname: str_opt("nickname").filter(|s| !s.trim().is_empty()),
        default_channel: str_opt("defaultChannel"),
        channel_password: str_opt("channelPassword").filter(|s| !s.is_empty()),
        server_password: str_opt("serverPassword").filter(|s| !s.is_empty()),
        auto_start: body.get("autoStart").and_then(|v| v.as_bool()),
    };
    match st.db.profile().update_instance(&id, &patch) {
        Ok(Some(_)) => Json(json!({ "success": true })).into_response(),
        Ok(None) => (
            StatusCode::NOT_FOUND,
            Json(json!({"error":"Bot not found"})),
        )
            .into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string(), "code":"INTERNAL_ERROR"})),
        )
            .into_response(),
    }
}

pub async fn delete_bot(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    if id == st.bot_id {
        return (
            StatusCode::CONFLICT,
            Json(json!({"error":"Cannot delete the active running bot instance"})),
        )
            .into_response();
    }
    if let Ok(Some(rel)) = st.db.profile().get_custom_avatar_path(&id) {
        remove_avatar_file(&st, &rel);
    }
    match st.db.profile().delete_instance(&id) {
        Ok(true) => Json(json!({ "success": true })).into_response(),
        Ok(false) => (
            StatusCode::NOT_FOUND,
            Json(json!({"error":"Bot not found"})),
        )
            .into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string(), "code":"INTERNAL_ERROR"})),
        )
            .into_response(),
    }
}

fn avatars_root(st: &AppState) -> std::path::PathBuf {
    if !st.data_dir.as_os_str().is_empty() {
        st.data_dir.join("avatars")
    } else {
        std::env::temp_dir().join("moneypenny-avatars")
    }
}

fn safe_avatar_filename(id: &str, ext: &str) -> Option<String> {
    let clean: String = id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
        .take(64)
        .collect();
    if clean.is_empty() || clean != id {
        return None;
    }
    Some(format!("{clean}.{ext}"))
}

fn safe_avatar_path(root: &std::path::Path, rel: &str) -> Option<std::path::PathBuf> {
    let name = rel.strip_prefix("avatars/").unwrap_or(rel);
    if name.is_empty() || name.contains('/') || name.contains('\\') || name.contains("..") {
        return None;
    }
    Some(root.join(name))
}

fn remove_avatar_file(st: &AppState, rel: &str) {
    let root = avatars_root(st);
    if let Some(path) = safe_avatar_path(&root, rel) {
        let _ = std::fs::remove_file(path);
    }
}

fn sniff_image_magic(bytes: &[u8], expected_mime: &str) -> bool {
    match expected_mime {
        "image/png" => bytes.len() >= 8 && &bytes[..8] == b"\x89PNG\r\n\x1a\n",
        "image/jpeg" => bytes.len() >= 3 && bytes[0] == 0xFF && bytes[1] == 0xD8 && bytes[2] == 0xFF,
        "image/webp" => bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WEBP",
        _ => false,
    }
}

pub async fn get_bot_avatar(
    State(st): State<AppState>,
    _user: AuthUser,
    Path(id): Path<String>,
) -> Response {
    let Ok(Some(rel)) = st.db.profile().get_custom_avatar_path(&id) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let root = avatars_root(&st);
    let Some(path) = safe_avatar_path(&root, &rel) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Ok(bytes) = std::fs::read(&path) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let mime = match path.extension().and_then(|e| e.to_str()) {
        Some("png") => "image/png",
        Some("webp") => "image/webp",
        _ => "image/jpeg",
    };
    (
        StatusCode::OK,
        [
            (axum::http::header::CONTENT_TYPE, mime),
            (axum::http::header::CACHE_CONTROL, "no-cache"),
        ],
        bytes,
    )
        .into_response()
}

pub async fn put_bot_avatar(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    let exists = id == st.bot_id || st.db.profile().get_instance(&id).ok().flatten().is_some();
    if !exists {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({"error":"Bot not found"})),
        )
            .into_response();
    }
    let Some(data_url) = body.get("dataUrl").and_then(|v| v.as_str()) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"dataUrl required"})),
        )
            .into_response();
    };
    let (mime, ext, b64) = if let Some(rest) = data_url.strip_prefix("data:image/png;base64,") {
        ("image/png", "png", rest)
    } else if let Some(rest) = data_url.strip_prefix("data:image/jpeg;base64,") {
        ("image/jpeg", "jpg", rest)
    } else if let Some(rest) = data_url.strip_prefix("data:image/webp;base64,") {
        ("image/webp", "webp", rest)
    } else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"dataUrl must be image/png|jpeg|webp base64"})),
        )
            .into_response();
    };
    let Some(filename) = safe_avatar_filename(&id, ext) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"invalid bot id for avatar"})),
        )
            .into_response();
    };
    use base64::Engine as _;
    let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(b64.trim()) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"invalid base64 image data"})),
        )
            .into_response();
    };
    if bytes.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"empty image"})),
        )
            .into_response();
    }
    if bytes.len() > 1024 * 1024 {
        return (
            StatusCode::PAYLOAD_TOO_LARGE,
            Json(json!({"error":"avatar exceeds 1MB limit"})),
        )
            .into_response();
    }
    if !sniff_image_magic(&bytes, mime) {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"image bytes do not match declared MIME type"})),
        )
            .into_response();
    }
    let root = avatars_root(&st);
    if let Err(e) = std::fs::create_dir_all(&root) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string()})),
        )
            .into_response();
    }
    if let Ok(Some(prev)) = st.db.profile().get_custom_avatar_path(&id) {
        remove_avatar_file(&st, &prev);
    }
    let dest = root.join(&filename);
    if let Err(e) = std::fs::write(&dest, &bytes) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string()})),
        )
            .into_response();
    }
    let rel = format!("avatars/{filename}");
    if let Err(e) = st.db.profile().set_custom_avatar_path(&id, Some(&rel)) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string()})),
        )
            .into_response();
    }
    Json(json!({ "path": rel })).into_response()
}

pub async fn delete_bot_avatar(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    if let Ok(Some(prev)) = st.db.profile().get_custom_avatar_path(&id) {
        remove_avatar_file(&st, &prev);
    }
    let _ = st.db.profile().set_custom_avatar_path(&id, None);
    StatusCode::NO_CONTENT.into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use mp_config::{BumperSource, QuietWindow, RadioConfig};

    #[test]
    fn radio_patch_keeps_lines_zones_sources_and_quiet_hours() {
        let prev = RadioConfig {
            station_id_lines: vec!["This is the station.".into()],
            quiet_hours: vec![QuietWindow {
                from: "01:00".into(),
                to: "02:00".into(),
            }],
            empty_channel_stop_seconds: 10,
            ..RadioConfig::default()
        };
        let patch = json!({
            "enabled": true,
            "emptyChannelStopSeconds": -1,
            "speechVolumePct": 85,
            "stationIdLines": ["This is the station.", "Stay tuned."],
            "timeCheckTimezones": ["America/Denver|Denver"],
            "sources": ["stationId", "timeCheck", "doctrine"],
            "profiles": {
                "focus": {
                    "name": "focus",
                    "music": { "select": { "bpmMax": 110, "mood": ["calm"] } },
                    "bumper": { "topics": ["ops"], "tone": "dry" }
                }
            },
            "icecast": { "enabled": false, "mountUrl": "" }
        });
        let next = patch_radio(&prev, &patch).expect("radio patch");
        assert_eq!(next.empty_channel_stop_seconds, -1);
        assert_eq!(
            next.station_id_lines,
            vec![
                "This is the station.".to_string(),
                "Stay tuned.".to_string()
            ]
        );
        assert_eq!(next.time_check_timezones, vec!["America/Denver|Denver"]);
        assert!(next.sources.contains(&BumperSource::Doctrine));
        assert_eq!(next.quiet_hours[0].from, "01:00");
        assert!(next.profiles.contains_key("lobby"));
        let select = next.profiles["focus"].music.select.as_ref().unwrap();
        assert_eq!(select.bpm_max, Some(110.0));
        assert_eq!(select.mood, vec!["calm".to_string()]);
        assert!(patch_radio(&prev, &json!({ "speechVolumePct": 140 })).is_err());
    }
}
