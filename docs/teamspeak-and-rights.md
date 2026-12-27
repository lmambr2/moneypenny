# TeamSpeak 6 Permissions, Default-Deny Rights & Live HUD

## 1. Required TeamSpeak 6 Bot Permissions

Grant the bot's TeamSpeak identity / server group (and WebQuery API key `TS6_API_KEY` on port `10080`):
- `b_virtualserver_client_list`, `b_virtualserver_channel_list`, `b_virtualserver_servergroup_list`
- `i_channel_subscribe_power` (allows `channelsubscribeall` for `auto_follow` presence events)
- `b_client_modify_own_description` (for Live HUD client description updates)
- `b_channel_modify_topic`, `b_channel_modify_description` (optional, if `hud.hud_channel_id > 0`)
- `i_client_move_power`, `i_client_kick_from_server_power`, `i_client_poke_power` (for `!moveclient`, `!moveall`, `!kick`, `!poke`)

`moneypenny-media` automatically fetches `/1/servergrouplist` over HTTP WebQuery (`x-api-key`) and expands numeric `client_servergroups` IDs (e.g. `"6,9"`) into human-readable group names (`["Server Admin", "Member"]`), while retaining numeric SGIDs so policies matching either name or ID work seamlessly.

---

## 2. Default-Deny Rank Hierarchy

Every surface (TeamSpeak chat, TeamSpeak poke, Voice STT/Duplex, Operator Console, LLM `BrainDisposer`, and `/mcp`) evaluates caller identity through `RightsEvaluator`:

`guest < member < dj < analyst < admin`

- **Web <-> TeamSpeak Linking:** Strictly **exact** case-sensitive nickname match (`rights.py::link_web_user_to_ts_groups`). Substring matching is permanently forbidden.
- **Doctrine Clearance Pre-Filtering:** Allowed classifications (`unclassified`, `org`, `restricted`, `classified`) are computed from the caller's TeamSpeak server groups (or admin role) and enforced **in SQL before** `FTS5` BM25 or vector cosine scoring.
- **Configure Live in Console:** Open **Settings -> Rights & TS Groups** to view live TeamSpeak 6 server groups, map them to `admin`, `analyst`, `dj`, and `member` tiers, and define per-command role overrides (`command = min_role`) with instant hot-reload.

---

## 3. Presence Autopilot, Dispatch & Live TeamSpeak HUD

- **Auto-Follow & Idle Channel (`auto_follow`, `idle_channel`):** Automatically follows the most-populated human TeamSpeak channel on `ts_client_enter` / `ts_client_leave` / `ts_client_moved`, or parks in `idle_channel` when the server empties.
- **Empty-Channel Auto-Pause (`radio.empty_channel_stop_sec`):** Optional grace period (`>= 0` seconds; `-1` disables) pausing active playback when alone and resuming automatically when a listener joins.
- **Live Nickname Sync (`bot_nickname`):** Automatically propagates `bot_nickname` to TeamSpeak via `clientupdate` (WebQuery fallback) on connect and settings reload.
- **Whisper & Broadcast Dispatch:** `!whisper <channel <id...>|client <id|nick...>|group <sgid>|all|clear>` routes TX audio via TS6 `VoiceWhisper` packets without altering the bot's parked channel; `!broadcast <msg>` and `!op broadcast <msg>` send server-wide text messages.
- **Live Ops HUD (`hud.enabled`, `hud.hud_channel_id`):** `TsHudSynchronizer` updates the bot's client description (and optional status channel topic + BBCode description) with Now Playing, Queue depth, Radio status, active `!op` Scribe status, and open Star Citizen Work Orders (debounced to avoid query spam).
