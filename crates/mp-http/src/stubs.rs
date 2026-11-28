// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Empty-but-shaped JSON so Vue pages do not 404. Domain logic is later phases.

use axum::Json;
use axum::extract::State;
use serde_json::{Value, json};

use crate::AppState;
use crate::authz::AuthUser;

pub async fn auth_status(State(st): State<AppState>, _user: AuthUser) -> Json<Value> {
    let yt = st.station.as_ref().is_some_and(|s| s.youtube.available());
    Json(json!({
        "platform": "youtube",
        "loggedIn": yt,
        "nickname": if yt { "YouTube (yt-dlp)" } else { "YouTube (yt-dlp not installed)" },
    }))
}
