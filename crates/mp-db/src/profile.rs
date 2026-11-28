// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! TeamSpeak profile toggles stored on `bot_instances`. Node `ProfileConfig` names.

use serde_json::{Value, json};

use crate::{Database, Result};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProfileConfig {
    pub avatar_enabled: bool,
    pub description_enabled: bool,
    pub nickname_enabled: bool,
    pub away_status_enabled: bool,
    pub channel_desc_enabled: bool,
    pub now_playing_msg_enabled: bool,
}

impl Default for ProfileConfig {
    fn default() -> Self {
        Self {
            avatar_enabled: true,
            description_enabled: true,
            nickname_enabled: true,
            away_status_enabled: true,
            channel_desc_enabled: true,
            now_playing_msg_enabled: true,
        }
    }
}

impl ProfileConfig {
    pub fn to_json(&self) -> Value {
        json!({
            "avatarEnabled": self.avatar_enabled,
            "descriptionEnabled": self.description_enabled,
            "nicknameEnabled": self.nickname_enabled,
            "awayStatusEnabled": self.away_status_enabled,
            "channelDescEnabled": self.channel_desc_enabled,
            "nowPlayingMsgEnabled": self.now_playing_msg_enabled,
        })
    }

    pub fn apply_patch(&mut self, body: &Value) {
        let flag = |key: &str, cur: &mut bool| {
            if let Some(v) = body.get(key).and_then(|v| v.as_bool()) {
                *cur = v;
            }
        };
        flag("avatarEnabled", &mut self.avatar_enabled);
        flag("descriptionEnabled", &mut self.description_enabled);
        flag("nicknameEnabled", &mut self.nickname_enabled);
        flag("awayStatusEnabled", &mut self.away_status_enabled);
        flag("channelDescEnabled", &mut self.channel_desc_enabled);
        flag("nowPlayingMsgEnabled", &mut self.now_playing_msg_enabled);
    }
}

pub struct ProfileStore<'a> {
    db: &'a Database,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BotInstanceRecord {
    pub id: String,
    pub name: String,
    pub server_address: String,
    pub server_port: u16,
    pub nickname: String,
    pub default_channel: String,
    pub channel_password: String,
    pub server_password: String,
    pub auto_start: bool,
    pub server_protocol: String,
    pub custom_avatar_path: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct BotInstanceInput {
    pub id: Option<String>,
    pub name: String,
    pub server_address: String,
    pub server_port: u16,
    pub nickname: String,
    pub default_channel: String,
    pub channel_password: String,
    pub server_password: String,
    pub auto_start: bool,
    pub server_protocol: String,
}

#[derive(Debug, Clone, Default)]
pub struct BotInstancePatch {
    pub name: Option<String>,
    pub server_address: Option<String>,
    pub server_port: Option<u16>,
    pub nickname: Option<String>,
    pub default_channel: Option<String>,
    pub channel_password: Option<String>,
    pub server_password: Option<String>,
    pub auto_start: Option<bool>,
}

impl ProfileStore<'_> {
    pub fn new(db: &Database) -> ProfileStore<'_> {
        ProfileStore { db }
    }

    pub fn list_instances(&self) -> Result<Vec<BotInstanceRecord>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, name, serverAddress, serverPort, nickname, defaultChannel,
                        channelPassword, serverPassword, autoStart, serverProtocol, custom_avatar_path
                 FROM bot_instances ORDER BY rowid ASC",
            )?;
            let rows = stmt
                .query_map([], row_to_instance)?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn get_instance(&self, id: &str) -> Result<Option<BotInstanceRecord>> {
        self.db.with_conn(|conn| {
            let row = conn.query_row(
                "SELECT id, name, serverAddress, serverPort, nickname, defaultChannel,
                        channelPassword, serverPassword, autoStart, serverProtocol, custom_avatar_path
                 FROM bot_instances WHERE id=?1",
                rusqlite::params![id],
                row_to_instance,
            );
            match row {
                Ok(rec) => Ok(Some(rec)),
                Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
                Err(e) => Err(e.into()),
            }
        })
    }

    pub fn create_instance(&self, input: &BotInstanceInput) -> Result<BotInstanceRecord> {
        let id = input
            .id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| format!("bot-{}", uuid::Uuid::new_v4()));
        let port = if input.server_port == 0 {
            9987
        } else {
            input.server_port
        };
        let proto = if input.server_protocol.trim().is_empty() {
            "ts6"
        } else {
            input.server_protocol.trim()
        };
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO bot_instances (
                    id, name, serverAddress, serverPort, nickname, defaultChannel,
                    channelPassword, autoStart, serverProtocol, ts6ApiKey, serverPassword
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, '', ?10)",
                rusqlite::params![
                    id,
                    input.name.trim(),
                    input.server_address.trim(),
                    i64::from(port),
                    input.nickname.trim(),
                    input.default_channel.trim(),
                    input.channel_password,
                    if input.auto_start { 1 } else { 0 },
                    proto,
                    input.server_password,
                ],
            )?;
            Ok(())
        })?;
        self.get_instance(&id)?
            .ok_or_else(|| crate::DbError::Message("created bot instance disappeared".into()))
    }

    pub fn update_instance(
        &self,
        id: &str,
        patch: &BotInstancePatch,
    ) -> Result<Option<BotInstanceRecord>> {
        let Some(mut cur) = self.get_instance(id)? else {
            return Ok(None);
        };
        if let Some(v) = &patch.name {
            cur.name = v.trim().to_string();
        }
        if let Some(v) = &patch.server_address {
            cur.server_address = v.trim().to_string();
        }
        if let Some(v) = patch.server_port {
            cur.server_port = v;
        }
        if let Some(v) = &patch.nickname {
            cur.nickname = v.trim().to_string();
        }
        if let Some(v) = &patch.default_channel {
            cur.default_channel = v.trim().to_string();
        }
        if let Some(v) = &patch.channel_password {
            cur.channel_password = v.clone();
        }
        if let Some(v) = &patch.server_password {
            cur.server_password = v.clone();
        }
        if let Some(v) = patch.auto_start {
            cur.auto_start = v;
        }
        self.db.with_conn(|conn| {
            conn.execute(
                "UPDATE bot_instances SET
                    name=?1, serverAddress=?2, serverPort=?3, nickname=?4,
                    defaultChannel=?5, channelPassword=?6, serverPassword=?7, autoStart=?8
                 WHERE id=?9",
                rusqlite::params![
                    cur.name,
                    cur.server_address,
                    i64::from(cur.server_port),
                    cur.nickname,
                    cur.default_channel,
                    cur.channel_password,
                    cur.server_password,
                    if cur.auto_start { 1 } else { 0 },
                    id,
                ],
            )?;
            Ok(())
        })?;
        self.get_instance(id)
    }

    pub fn delete_instance(&self, id: &str) -> Result<bool> {
        self.db.with_conn(|conn| {
            let n = conn.execute(
                "DELETE FROM bot_instances WHERE id=?1",
                rusqlite::params![id],
            )?;
            Ok(n > 0)
        })
    }

    pub fn get_custom_avatar_path(&self, id: &str) -> Result<Option<String>> {
        self.db.with_conn(|conn| {
            let row = conn.query_row(
                "SELECT custom_avatar_path FROM bot_instances WHERE id=?1",
                rusqlite::params![id],
                |r| r.get::<_, Option<String>>(0),
            );
            match row {
                Ok(p) => Ok(p.filter(|s| !s.trim().is_empty())),
                Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
                Err(e) => Err(e.into()),
            }
        })
    }

    pub fn set_custom_avatar_path(&self, id: &str, path: Option<&str>) -> Result<()> {
        self.db.with_conn(|conn| {
            let n = conn.execute(
                "UPDATE bot_instances SET custom_avatar_path=?1 WHERE id=?2",
                rusqlite::params![path, id],
            )?;
            if n == 0 && path.is_some() {
                conn.execute(
                    "INSERT INTO bot_instances (
                        id, name, serverAddress, serverPort, nickname, defaultChannel, channelPassword,
                        custom_avatar_path
                     ) VALUES (?1, 'Moneypenny', '', 9987, 'Moneypenny', '', '', ?2)",
                    rusqlite::params![id, path],
                )?;
            }
            Ok(())
        })
    }

    /// `BOT_ID` when set, otherwise the only `bot_instances` row.
    /// Several rows and no env var stay on `"default"`.
    pub fn active_id(&self) -> String {
        if let Ok(id) = std::env::var("BOT_ID") {
            let id = id.trim();
            if !id.is_empty() {
                return id.to_string();
            }
        }
        self.db
            .with_conn(|conn| {
                let mut stmt = conn.prepare("SELECT id FROM bot_instances")?;
                let ids = stmt
                    .query_map([], |r| r.get::<_, String>(0))?
                    .collect::<std::result::Result<Vec<_>, _>>()?;
                if ids.len() == 1 {
                    Ok(ids.into_iter().next().unwrap_or_else(|| "default".into()))
                } else {
                    Ok("default".into())
                }
            })
            .unwrap_or_else(|_| "default".into())
    }

    pub fn get(&self, bot_id: &str) -> Result<ProfileConfig> {
        self.db.with_conn(|conn| {
            let row = conn.query_row(
                "SELECT profile_avatar_enabled, profile_description_enabled, profile_nickname_enabled,
                        profile_away_enabled, profile_channel_desc_enabled, profile_now_playing_enabled
                 FROM bot_instances WHERE id=?1",
                rusqlite::params![bot_id],
                |r| {
                    Ok(ProfileConfig {
                        avatar_enabled: r.get::<_, i64>(0)? != 0,
                        description_enabled: r.get::<_, i64>(1)? != 0,
                        nickname_enabled: r.get::<_, i64>(2)? != 0,
                        away_status_enabled: r.get::<_, i64>(3)? != 0,
                        channel_desc_enabled: r.get::<_, i64>(4)? != 0,
                        now_playing_msg_enabled: r.get::<_, i64>(5)? != 0,
                    })
                },
            );
            match row {
                Ok(cfg) => Ok(cfg),
                Err(rusqlite::Error::QueryReturnedNoRows) => Ok(ProfileConfig::default()),
                Err(e) => Err(e.into()),
            }
        })
    }

    pub fn save(&self, bot_id: &str, cfg: &ProfileConfig) -> Result<ProfileConfig> {
        let b = |v: bool| if v { 1 } else { 0 };
        self.db.with_conn(|conn| {
            let n = conn.execute(
                "UPDATE bot_instances SET
                    profile_avatar_enabled=?1, profile_description_enabled=?2,
                    profile_nickname_enabled=?3, profile_away_enabled=?4,
                    profile_channel_desc_enabled=?5, profile_now_playing_enabled=?6
                 WHERE id=?7",
                rusqlite::params![
                    b(cfg.avatar_enabled),
                    b(cfg.description_enabled),
                    b(cfg.nickname_enabled),
                    b(cfg.away_status_enabled),
                    b(cfg.channel_desc_enabled),
                    b(cfg.now_playing_msg_enabled),
                    bot_id,
                ],
            )?;
            if n == 0 {
                conn.execute(
                    "INSERT INTO bot_instances (
                        id, name, serverAddress, serverPort, nickname, defaultChannel, channelPassword,
                        profile_avatar_enabled, profile_description_enabled, profile_nickname_enabled,
                        profile_away_enabled, profile_channel_desc_enabled, profile_now_playing_enabled
                     ) VALUES (?1, 'Moneypenny', '', 0, 'Moneypenny', '', '', ?2, ?3, ?4, ?5, ?6, ?7)",
                    rusqlite::params![
                        bot_id,
                        b(cfg.avatar_enabled),
                        b(cfg.description_enabled),
                        b(cfg.nickname_enabled),
                        b(cfg.away_status_enabled),
                        b(cfg.channel_desc_enabled),
                        b(cfg.now_playing_msg_enabled),
                    ],
                )?;
            }
            Ok(())
        })?;
        self.get(bot_id)
    }
}

fn row_to_instance(r: &rusqlite::Row<'_>) -> rusqlite::Result<BotInstanceRecord> {
    Ok(BotInstanceRecord {
        id: r.get(0)?,
        name: r.get(1)?,
        server_address: r.get(2)?,
        server_port: r.get::<_, i64>(3)?.clamp(0, 65535) as u16,
        nickname: r.get(4)?,
        default_channel: r.get(5)?,
        channel_password: r.get(6)?,
        server_password: r.get(7)?,
        auto_start: r.get::<_, i64>(8)? != 0,
        server_protocol: r.get(9)?,
        custom_avatar_path: r.get::<_, Option<String>>(10)?.filter(|s| !s.trim().is_empty()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Database;
    use serde_json::json;

    #[test]
    fn put_roundtrips_node_field_names() {
        let db = Database::open_in_memory().unwrap();
        let mut cfg = ProfileConfig::default();
        cfg.apply_patch(&json!({"awayStatusEnabled": false, "nowPlayingMsgEnabled": false}));
        let saved = db.profile().save("bot-1", &cfg).unwrap();
        let v = saved.to_json();
        assert_eq!(v["awayStatusEnabled"], false);
        assert_eq!(v["nowPlayingMsgEnabled"], false);
        assert_eq!(v["avatarEnabled"], true);
        let again = db.profile().get("bot-1").unwrap();
        assert!(!again.away_status_enabled);
    }
}
