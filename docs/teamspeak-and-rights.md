# TeamSpeak 6 Permissions, Default-Deny Rights & Live HUD

## 1. Required TeamSpeak 6 Bot Permissions

Grant the bot's TeamSpeak identity / server group (and WebQuery API key `TS6_API_KEY` on port `10080`):
- `b_virtualserver_client_list`, `b_virtualserver_channel_list`, `b_virtualserver_servergroup_list`
- `i_channel_subscribe_power` (allows `channelsubscribeall` for `auto_follow` presence events)
- `b_client_modify_own_description` (for Live HUD client description updates)
- `b_channel_modify_topic`, `b_channel_modify_description` (optional, if `hud.hud_channel_id > 0`)
- `i_client_move_power`, `i_client_kick_from_server_power`, `i_client_kick_from_channel_power`, `i_client_poke_power` (for `!moveclient`, `!moveall`, `!kick`, `!channelkick`, `!poke`)
- `i_client_ban_power`, `b_client_ban_list`, `b_client_ban_delete` (for `!ban`, `!banlist`, `!unban`)
- `i_group_member_add_power`, `i_group_member_remove_power` (for `!servergroup add|remove`)
- `i_client_server_textmessage_power` (for `!broadcast`)

`moneypenny-media` automatically fetches `/1/servergrouplist` over HTTP WebQuery (`x-api-key`) and expands numeric `client_servergroups` IDs (e.g. `"6,9"`) into human-readable group names (`["Server Admin", "Member"]`), while retaining numeric SGIDs so policies matching either name or ID work seamlessly. All admin RPCs prefer HTTP WebQuery (`:10080`) with automatic UDP fallback via `tsclient-rs`, checking TeamSpeak's embedded `status.code` so permission or lookup failures surface honestly.

---

## 2. Default-Deny Rank Hierarchy & Rank-Gated Admin Commands

Every surface (TeamSpeak chat, TeamSpeak poke, Voice STT/Duplex, Operator Console, LLM `BrainDisposer`, and `/mcp`) evaluates caller identity through `RightsEvaluator`:

`guest < member < dj < analyst < admin`

- **Web <-> TeamSpeak Linking:** Strictly **exact** case-sensitive nickname match (`rights.py::link_web_user_to_ts_groups`). Substring matching is permanently forbidden.
- **Doctrine Clearance Pre-Filtering:** Allowed classifications (`unclassified`, `org`, `restricted`, `classified`) are computed from the caller's TeamSpeak server groups (or admin role) and enforced **in SQL before** `FTS5` BM25 or vector cosine scoring.
- **TeamSpeak Presence & Moderation Commands:**
  - `member`: `!clients` (`!who`, `!whois`), `!channels`
  - `dj`: `!follow`, `!move <channel>`, `!poke <nick> <msg>`
  - `admin` (default; overridable per command): `!kick <nick> [reason]`, `!channelkick <nick> [reason]` (`!ckick`), `!ban <nick|uid> [15m|2h|7d|perm] [reason]`, `!banlist` (`!bans`), `!unban <ban_id|uid|nick>` (also removes music blacklist entries by track key/title), `!moveclient <nick> <channel>`, `!moveall <channel>`, `!servergroup [list | add <nick> <group> | remove <nick> <group>]` (`!sg`), `!broadcast <msg>` (`!gm`).
- **Rank-Gated `!ask` & Voice Tool Calling:** `BrainDisposer.openai_tools(caller)` dynamically exposes TS6 admin commands in the tool schema **only** to callers cleared by `RightsEvaluator` (and always re-checks rights before dispatch). Non-admin callers never see or execute moderation tools, while `/mcp` continues to require `"confirmed": true` on `kick`, `moveall`, and `blacklist`.
- **Configure Live in Console:** Open **Settings -> Rights & TS Groups** to view live TeamSpeak 6 server groups, map them to `admin`, `analyst`, `dj`, and `member` tiers, and configure **Per-Command Rank & Server Group Overrides** (one `command = min_role | sgids | uids` per line, e.g. `kick = admin | 8`, `patchdiff = dj`, or `moveclient = analyst | 8, 9`) with instant hot-reload.

---

## 3. Presence Autopilot, Dispatch & Live TeamSpeak HUD

- **Auto-Follow & Idle Channel (`auto_follow = true`, `idle_channel`):** Automatically follows the most-populated non-AFK/non-Away TeamSpeak channel on `ts_client_enter` / `ts_client_leave` / `ts_client_moved` (plus a 30 s reconciliation loop), or parks in `idle_channel` when no listeners remain in active channels. AFK / Away channels never count as active listeners and never trap the bot.
- **Empty-Channel / Empty-Server Auto-Pause (`radio.empty_channel_stop_sec = 10`):** Grace period (`>= 0` seconds; default `10`, `-1` disables) pausing playback when Moneypenny has zero non-AFK listeners (or TeamSpeak disconnects) and holding radio cold-start while TeamSpeak is empty. As soon as a user joins any non-AFK channel, Moneypenny moves to their channel and immediately resumes playback (unless manually paused/stopped by an operator).
- **Live Nickname Sync (`bot_nickname`):** Automatically propagates `bot_nickname` to TeamSpeak via `clientupdate` (WebQuery fallback) on connect and settings reload.
- **Whisper & Broadcast Dispatch:** `!whisper <channel <id...>|client <id|nick...>|group <sgid>|all|clear>` routes TX audio via TS6 `VoiceWhisper` packets without altering the bot's parked channel; `!broadcast <msg>` and `!op broadcast <msg>` send server-wide text messages.
- **Live Ops HUD (`hud.enabled`, `hud.hud_channel_id`):** `TsHudSynchronizer` updates the bot's client description (and optional status channel topic + BBCode description) with Now Playing, Queue depth, Radio status, active `!op` Scribe status, and open Star Citizen Work Orders (debounced to avoid query spam).
