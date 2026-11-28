// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

use axum::Json;
use axum::extract::{Path, Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::AppState;
use crate::authz::{AdminUser, AuthUser, deny_unless};
use crate::bot_api::{bot_status_json, broadcast_state, queue_json};
use crate::json_song::{queued_from_body, queued_json, track_json};
use mp_control::{ParsedCommand, parse_command};
use mp_music::{PlayMode, QueueSource, QueuedSong, replace_queue_with_song};

fn unknown_bot(st: &AppState, id: &str) -> Option<Response> {
    if id != st.bot_id {
        Some(
            (
                StatusCode::NOT_FOUND,
                Json(json!({"error":"Bot not found"})),
            )
                .into_response(),
        )
    } else {
        None
    }
}

fn no_station() -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({"error":"music station not ready"})),
    )
        .into_response()
}

fn platform_flag(platform: Option<&str>) -> &'static str {
    match platform {
        Some("youtube") => "-y ",
        Some("stream") => "-s ",
        Some("local") => "-l ",
        _ => "",
    }
}

/// Missing/empty → youtube (Node parsePlatformOrDefault). Explicit unknown → 400.
#[allow(clippy::result_large_err)]
fn parse_platform_or_default(platform: Option<&str>) -> Result<mp_music::Platform, Response> {
    match platform.map(str::trim).filter(|s| !s.is_empty()) {
        None => Ok(mp_music::Platform::Youtube),
        Some("local") => Ok(mp_music::Platform::Local),
        Some("youtube") => Ok(mp_music::Platform::Youtube),
        Some("stream") => Ok(mp_music::Platform::Stream),
        _ => Err((
            StatusCode::BAD_REQUEST,
            Json(json!({
                "error": "platform must be local, youtube, or stream",
                "code": "VALIDATION_ERROR",
            })),
        )
            .into_response()),
    }
}

#[allow(clippy::result_large_err)]
async fn run_named(
    st: &AppState,
    user: &AuthUser,
    name: &str,
    args: &str,
) -> Result<String, Response> {
    deny_unless(st, user, name)?;
    let Some(ex) = st.executor.as_ref() else {
        return Err(no_station());
    };
    let line = if args.is_empty() {
        format!("{}{name}", ex.prefix)
    } else {
        format!("{}{name} {args}", ex.prefix)
    };
    let cmd = parse_command(&line, &ex.prefix, &Default::default()).unwrap_or(ParsedCommand {
        name: name.to_string(),
        args: args.to_string(),
        raw_args: if args.is_empty() {
            vec![]
        } else {
            args.split_whitespace().map(str::to_string).collect()
        },
        flags: Default::default(),
    });
    let subject = mp_rights::Subject {
        uid: format!("web:{}", user.id),
        server_groups: Vec::new(),
        nickname: Some(user.username.clone()),
    };
    // HTTP already passed deny_unless (admin bypass / rights engine).
    Ok(crate::command::dispatch_command(
        &cmd,
        &subject,
        mp_rights::Scope::Chat,
        ex,
        None,
        &st.db,
        &st.brain,
        st.rag.as_deref(),
        Some(&st.radio),
        Some(&st.roast),
        Some(&st.voice),
        Some(&st.sc_org),
        mp_music::VoteAudience::NotOnTeamspeak,
        None,
    )
    .await
    .unwrap_or_default())
}

pub async fn play(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let q = body.get("query").and_then(|v| v.as_str()).unwrap_or("");
    if q.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"query is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    }
    let args = format!(
        "{}{q}",
        platform_flag(body.get("platform").and_then(|v| v.as_str()))
    );
    match run_named(&st, &user, "play", &args).await {
        Ok(message) => {
            record_current(&st);
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

pub async fn add(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let q = body.get("query").and_then(|v| v.as_str()).unwrap_or("");
    let args = format!(
        "{}{q}",
        platform_flag(body.get("platform").and_then(|v| v.as_str()))
    );
    match run_named(&st, &user, "add", &args).await {
        Ok(message) => {
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

async fn simple_cmd(st: AppState, user: AuthUser, id: String, name: &str) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    match run_named(&st, &user, name, "").await {
        Ok(message) => {
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

pub async fn pause(State(st): State<AppState>, user: AuthUser, Path(id): Path<String>) -> Response {
    simple_cmd(st, user, id, "pause").await
}
pub async fn resume(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
) -> Response {
    simple_cmd(st, user, id, "resume").await
}
pub async fn next(State(st): State<AppState>, user: AuthUser, Path(id): Path<String>) -> Response {
    simple_cmd(st, user, id, "skip").await
}
pub async fn prev(State(st): State<AppState>, user: AuthUser, Path(id): Path<String>) -> Response {
    simple_cmd(st, user, id, "prev").await
}
pub async fn stop(
    State(st): State<AppState>,
    admin: AdminUser,
    Path(id): Path<String>,
) -> Response {
    simple_cmd(st, admin.0, id, "stop").await
}

pub async fn elapsed(
    State(st): State<AppState>,
    _user: AuthUser,
    Path(id): Path<String>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let e = st
        .station
        .as_ref()
        .map(|s| s.player.get_elapsed())
        .unwrap_or(0.0);
    Json(json!({ "elapsed": e })).into_response()
}

pub async fn queue_get(
    State(st): State<AppState>,
    _user: AuthUser,
    Path(id): Path<String>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    Json(json!({
        "queue": queue_json(&st),
        "status": bot_status_json(&st),
    }))
    .into_response()
}

pub async fn queue_remove(
    State(st): State<AppState>,
    admin: AdminUser,
    Path((id, index)): Path<(String, i32)>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    match run_named(&st, &admin.0, "remove", &index.to_string()).await {
        Ok(message) => {
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

pub async fn volume(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let vol = body.get("volume").and_then(|v| v.as_i64()).unwrap_or(-1);
    match run_named(&st, &user, "vol", &vol.to_string()).await {
        Ok(message) => {
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

pub async fn mode(
    State(st): State<AppState>,
    admin: AdminUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let m = body.get("mode").and_then(|v| v.as_str()).unwrap_or("");
    match run_named(&st, &admin.0, "mode", m).await {
        Ok(message) => {
            broadcast_state(&st);
            Json(json!({ "message": message })).into_response()
        }
        Err(r) => r,
    }
}

pub async fn play_at(
    State(st): State<AppState>,
    admin: AdminUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    if let Err(r) = deny_unless(&st, &admin.0, "play") {
        return r;
    }
    let Some(index) = body
        .get("index")
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
    else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"index is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    station.note_user_intent();
    let song = {
        let mut q = station.queue.lock().expect("queue");
        if index >= q.size() {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({"error":"Invalid queue index","code":"VALIDATION_ERROR"})),
            )
                .into_response();
        }
        station.player.stop();
        station.player.reset_failures();
        q.play_at(index)
    };
    let Some(song) = song else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"Invalid queue index"})),
        )
            .into_response();
    };
    if !station.resolve_and_play_async(&song).await {
        return Json(json!({ "message": format!("Cannot play: {}", song.name) })).into_response();
    }
    record_song(&st, &song);
    broadcast_state(&st);
    Json(json!({ "message": format!("Now playing: {} - {}", song.name, song.artist) }))
        .into_response()
}

pub async fn play_song(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    if let Err(r) = deny_unless(&st, &user, "play") {
        return r;
    }
    let Some(song_v) = body.get("song") else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"song object with id and platform is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    };
    let Some(queued) = queued_from_body(song_v) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"song object with id and platform is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    station.note_user_intent();
    let busy = station.player.get_state() != mp_music::PlayerState::Idle
        || station.queue.lock().expect("queue").size() > 0;
    if busy
        && let Err(r) = deny_unless(&st, &user, "clear") {
            return r;
        }
    {
        let mut q = station.queue.lock().expect("queue");
        replace_queue_with_song(&mut q, queued.clone());
    }
    station.player.reset_failures();
    if !station.resolve_and_play_async(&queued).await {
        return Json(json!({
            "ok": false,
            "message": format!("Cannot play \"{}\" (source or region restriction)", queued.name)
        }))
        .into_response();
    }
    record_song(&st, &queued);
    broadcast_state(&st);
    Json(json!({
        "ok": true,
        "message": format!("Now playing: {} - {}", queued.name, queued.artist)
    }))
    .into_response()
}

pub async fn add_song(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    if let Err(r) = deny_unless(&st, &user, "add") {
        return r;
    }
    let Some(queued) = body.get("song").and_then(queued_from_body) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"song object with id and platform is required","code":"VALIDATION_ERROR"})),
        )
            .into_response();
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    station.note_user_intent();
    let was_idle = station.player.get_state() == mp_music::PlayerState::Idle;
    let at = {
        let mut q = station.queue.lock().expect("queue");
        q.add(queued.clone())
    };
    if was_idle {
        {
            let mut q = station.queue.lock().expect("queue");
            q.play_at(at);
        }
        station.player.reset_failures();
        let _ = station.resolve_and_play_async(&queued).await;
        record_song(&st, &queued);
        broadcast_state(&st);
        return Json(json!({
            "message": format!("Now playing: {} - {}", queued.name, queued.artist)
        }))
        .into_response();
    }
    broadcast_state(&st);
    Json(json!({
        "message": format!("Added to queue: {} - {} (up next)", queued.name, queued.artist)
    }))
    .into_response()
}

pub async fn play_by_id(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    if let Err(r) = deny_unless(&st, &user, "play") {
        return r;
    }
    let song_id = body.get("songId").and_then(|v| v.as_str()).unwrap_or("");
    let plat = match parse_platform_or_default(body.get("platform").and_then(|v| v.as_str())) {
        Ok(p) => p,
        Err(r) => return r,
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    station.note_user_intent();
    let Some(track) = station.song_by_id_platform_async(song_id, plat).await else {
        return Json(json!({ "message": "Song not found" })).into_response();
    };
    let queued = QueuedSong::from_track(track, QueueSource::User);
    let busy = station.player.get_state() != mp_music::PlayerState::Idle
        || station.queue.lock().expect("queue").size() > 0;
    if busy
        && let Err(r) = deny_unless(&st, &user, "clear") {
            return r;
        }
    {
        let mut q = station.queue.lock().expect("queue");
        replace_queue_with_song(&mut q, queued.clone());
    }
    station.player.reset_failures();
    if !station.resolve_and_play_async(&queued).await {
        return Json(json!({ "ok": false, "message": format!("Cannot play: {}", queued.name) }))
            .into_response();
    }
    record_song(&st, &queued);
    broadcast_state(&st);
    Json(json!({
        "ok": true,
        "message": format!("Now playing: {} - {}", queued.name, queued.artist)
    }))
    .into_response()
}

pub async fn add_by_id(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let song_id = body.get("songId").and_then(|v| v.as_str()).unwrap_or("");
    let plat = match parse_platform_or_default(body.get("platform").and_then(|v| v.as_str())) {
        Ok(p) => p,
        Err(r) => return r,
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    let Some(track) = station.song_by_id_platform_async(song_id, plat).await else {
        return Json(json!({ "message": "Song not found" })).into_response();
    };
    add_song(
        State(st),
        user,
        Path(id),
        Json(json!({ "song": track_json(&track) })),
    )
    .await
}

pub async fn play_next_song(
    State(st): State<AppState>,
    user: AuthUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    if let Err(r) = deny_unless(&st, &user, "playnext") {
        return r;
    }
    let Some(queued) = body.get("song").and_then(queued_from_body) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"song object with id and platform is required"})),
        )
            .into_response();
    };
    let Some(station) = st.station.as_ref() else {
        return no_station();
    };
    station.note_user_intent();
    station
        .queue
        .lock()
        .expect("queue")
        .add_next(queued.clone());
    broadcast_state(&st);
    Json(json!({
        "ok": true,
        "message": format!("Added next: {} - {}", queued.name, queued.artist)
    }))
    .into_response()
}

pub async fn seek(
    State(st): State<AppState>,
    _admin: AdminUser,
    Path(id): Path<String>,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let Some(pos) = body.get("position").and_then(json_seek_seconds) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(
                json!({"error":"position must be a non-negative number","code":"VALIDATION_ERROR"}),
            ),
        )
            .into_response();
    };
    if let Some(station) = st.station.as_ref() {
        let _ = station.player.seek(pos);
    }
    Json(json!({
        "message": format!("Seeked to {}s", pos.floor() as i64),
        "seekOffset": pos,
    }))
    .into_response()
}

fn json_seek_seconds(v: &Value) -> Option<f64> {
    let n = match v {
        Value::Number(n) => n.as_f64()?,
        Value::String(s) => s.trim().parse().ok()?,
        _ => return None,
    };
    if n.is_finite() && n >= 0.0 {
        Some(n)
    } else {
        None
    }
}

pub async fn history(
    State(st): State<AppState>,
    _user: AuthUser,
    Path(id): Path<String>,
    Query(q): Query<HistoryQuery>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let limit = q.limit.unwrap_or(50).clamp(1, 200);
    let rows = st.db.play_history().list(&id, limit).unwrap_or_default();
    let history: Vec<Value> = rows
        .into_iter()
        .map(|r| {
            json!({
                "id": r.song_id,
                "name": r.song_name,
                "artist": r.artist,
                "album": r.album,
                "duration": 0,
                "coverUrl": r.cover_url,
                "platform": r.platform,
                "playedAt": r.played_at,
            })
        })
        .collect();
    Json(json!({ "history": history })).into_response()
}

#[derive(Deserialize)]
pub struct HistoryQuery {
    limit: Option<u32>,
}

pub async fn profile_get(
    State(st): State<AppState>,
    Path(id): Path<String>,
    _user: AuthUser,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    match st.db.profile().get(&st.bot_id) {
        Ok(cfg) => Json(cfg.to_json()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string()})),
        )
            .into_response(),
    }
}

pub async fn profile_put(
    State(st): State<AppState>,
    Path(id): Path<String>,
    _admin: AdminUser,
    Json(body): Json<Value>,
) -> Response {
    if let Some(r) = unknown_bot(&st, &id) {
        return r;
    }
    let mut cfg = match st.db.profile().get(&st.bot_id) {
        Ok(cfg) => cfg,
        Err(e) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"error": e.to_string()})),
            )
                .into_response();
        }
    };
    cfg.apply_patch(&body);
    match st.db.profile().save(&st.bot_id, &cfg) {
        Ok(saved) => Json(saved.to_json()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": e.to_string()})),
        )
            .into_response(),
    }
}

fn record_current(st: &AppState) {
    if let Some(station) = st.station.as_ref()
        && let Some(s) = station.queue.lock().expect("queue").current() {
            record_song(st, &s);
        }
}

fn record_song(st: &AppState, s: &QueuedSong) {
    let _ = st.db.play_history().insert(
        &st.bot_id,
        &s.id,
        &s.name,
        &s.artist,
        &s.album,
        s.platform.as_str(),
        &s.cover_url,
    );
}

#[allow(dead_code)]
fn _touch_parse() {
    let _ = parse_command("!play x", "!", &Default::default());
    let _ = PlayMode::Sequential;
    let _ = queued_json;
}
