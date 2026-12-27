"""Idempotent, non-destructive v1 -> v2 migration utility.

Reads legacy `bot/data/moneypenny.db` (read-only) and optional `bot/data/config.json`,
copies all user/music/memory/KG/hangar/economy/roast state into a clean v2 SQLite DB,
translates non-secret settings into the versioned `settings` table, and reports any
secrets found in `config.json` that should be moved to `systemd` `secrets.env`.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from moneypenny.config import AppSettings
from moneypenny.db.store import Database

_EXTERNAL_ENV_MAPPING = {
    "llmApiKey": "LLM_API_KEY",
    "tsPassword": "TS6_SERVER_PASSWORD",
    "serverPassword": "TS6_SERVER_PASSWORD",
    "ts6ApiKey": "TS6_API_KEY",
    "webQueryApiKey": "TS6_API_KEY",
    "uexApiKey": "UEX_API_KEY",
    "mcpToken": "MCP_TOKEN",
    "tidalToken": "TIDAL_TOKEN",
    "spotifyClientSecret": "SPOTIFY_CLIENT_SECRET",
}


@dataclass
class MigrationReport:
    counts: dict[str, int] = field(default_factory=dict)
    settings_migrated: bool = False
    required_env_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _copy_rows(
    src: sqlite3.Connection,
    dst: Database,
    table: str,
    src_query: str,
    dst_insert: str,
    transform: Any | None = None,
) -> int:
    if not _table_exists(src, table):
        return 0
    rows = src.execute(src_query).fetchall()
    copied = 0
    with dst._lock:
        for row in rows:
            vals = transform(row) if transform else tuple(row)
            cur = dst._conn.execute(dst_insert, vals)
            if cur.rowcount > 0:
                copied += 1
        dst._conn.commit()
    return copied


def migrate_v1_to_v2(
    *,
    v1_db_path: Path,
    v2_db_path: Path,
    v1_config_path: Path | None = None,
) -> MigrationReport:
    report = MigrationReport()
    if not v1_db_path.is_file():
        raise FileNotFoundError(f"v1 database not found: {v1_db_path}")

    # Open v1 DB read-only so source production data is never mutated.
    src = sqlite3.connect(f"file:{v1_db_path.resolve()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = Database(v2_db_path)

    try:
        report.counts["users"] = _copy_rows(
            src,
            dst,
            "users",
            "SELECT id, username, passwordHash, role, createdAt, updatedAt FROM users",
            """
            INSERT OR IGNORE INTO users(id, username, password_hash, role, ts_nickname, created_at, updated_at)
            VALUES (?, ?, ?, ?, NULL, ?, ?)
            """,
        )

        report.counts["user_audit"] = _copy_rows(
            src,
            dst,
            "user_audit",
            "SELECT timestamp, actorId, actorUsername, targetUserId, targetUsername, action FROM user_audit",
            """
            INSERT INTO user_audit(timestamp, actor_id, actor_username, target_user_id, target_username, action)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM user_audit
                WHERE timestamp = ? AND action = ? AND COALESCE(target_user_id, '') = COALESCE(?, '')
            )
            """,
            transform=lambda r: (
                r["timestamp"],
                r["actorId"],
                r["actorUsername"],
                r["targetUserId"],
                r["targetUsername"],
                r["action"],
                r["timestamp"],
                r["action"],
                r["targetUserId"],
            ),
        )

        report.counts["play_history"] = _copy_rows(
            src,
            dst,
            "play_history",
            "SELECT songId, songName, artist, album, platform, playedAt FROM play_history ORDER BY id ASC",
            """
            INSERT INTO play_history(song_id, song_name, artist, album, platform, played_at)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM play_history WHERE song_id = ? AND played_at = ?
            )
            """,
            transform=lambda r: (
                r["songId"],
                r["songName"],
                r["artist"],
                r["album"],
                r["platform"],
                r["playedAt"],
                r["songId"],
                r["playedAt"],
            ),
        )

        report.counts["track_tags"] = _copy_rows(
            src,
            dst,
            "track_tags",
            """
            SELECT track_key, genre, subgenre, mood, musical_key, key_scale, bpm, energy,
                   danceability, bumper, bumper_kind, ops_scope, rating_avg,
                   COALESCE(rating_count, 0), source, updated_at
            FROM track_tags
            """,
            """
            INSERT OR IGNORE INTO track_tags(
                track_key, genre, subgenre, mood, musical_key, key_scale, bpm, energy,
                danceability, bumper, bumper_kind, ops_scope, rating_avg, rating_count, source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
        )

        report.counts["track_ratings"] = _copy_rows(
            src,
            dst,
            "track_ratings",
            "SELECT track_key, rater, stars, updated_at FROM track_ratings WHERE stars BETWEEN 1 AND 5",
            "INSERT OR IGNORE INTO track_ratings(track_key, rater, stars, updated_at) VALUES (?, ?, ?, ?)",
        )

        report.counts["yt_saved"] = _copy_rows(
            src,
            dst,
            "yt_saved",
            "SELECT video_id, path, title, artist, duration, created_at FROM yt_saved",
            (
                "INSERT OR IGNORE INTO yt_saved(video_id, path, title, artist, duration, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
        )

        report.counts["playback_blacklist"] = _copy_rows(
            src,
            dst,
            "playback_blacklist",
            "SELECT track_key, platform, name, artist, reason, created_by, created_at FROM playback_blacklist",
            """
            INSERT OR IGNORE INTO playback_blacklist(track_key, platform, name, artist, reason, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
        )

        report.counts["user_memory"] = _copy_rows(
            src,
            dst,
            "user_memory",
            "SELECT user_uid, fact, created_at FROM user_memory",
            """
            INSERT INTO user_memory(user_uid, fact, created_at)
            SELECT ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM user_memory WHERE user_uid = ? AND fact = ? AND created_at = ?
            )
            """,
            transform=lambda r: (
                r["user_uid"],
                r["fact"],
                r["created_at"],
                r["user_uid"],
                r["fact"],
                r["created_at"],
            ),
        )

        report.counts["kg_facts"] = _copy_rows(
            src,
            dst,
            "kg_facts",
            "SELECT subject, fact, valid_from, valid_until, diary, created_by_uid, created_at FROM kg_facts",
            """
            INSERT INTO kg_facts(subject, fact, valid_from, valid_until, diary, created_by_uid, created_at)
            SELECT ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM kg_facts WHERE subject = ? AND fact = ? AND created_at = ?
            )
            """,
            transform=lambda r: (
                r["subject"],
                r["fact"],
                r["valid_from"],
                r["valid_until"],
                r["diary"],
                r["created_by_uid"],
                r["created_at"],
                r["subject"],
                r["fact"],
                r["created_at"],
            ),
        )

        report.counts["hangar_profiles"] = _copy_rows(
            src,
            dst,
            "hangar_profiles",
            "SELECT owner_key, uid, callsign, display_name, updated_at FROM hangar_profiles",
            (
                "INSERT OR IGNORE INTO hangar_profiles(owner_key, uid, callsign, display_name, updated_at) "
                "VALUES (?, ?, ?, ?, ?)"
            ),
        )

        report.counts["user_ships"] = _copy_rows(
            src,
            dst,
            "user_ships",
            "SELECT owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at FROM user_ships",
            """
            INSERT OR IGNORE INTO user_ships(owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
        )

        report.counts["work_orders"] = _copy_rows(
            src,
            dst,
            "work_orders",
            "SELECT item_name, qty, lines_json, created_by, created_at FROM work_orders",
            """
            INSERT INTO work_orders(item_name, qty, lines_json, created_by, created_at)
            SELECT ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM work_orders WHERE item_name = ? AND qty = ? AND created_at = ?
            )
            """,
            transform=lambda r: (
                r["item_name"],
                r["qty"],
                r["lines_json"],
                r["created_by"],
                r["created_at"],
                r["item_name"],
                r["qty"],
                r["created_at"],
            ),
        )

        report.counts["roast_quotes"] = _copy_rows(
            src,
            dst,
            "roast_quotes",
            "SELECT user_uid, user_name, text, created_at, score, reason FROM roast_quotes",
            """
            INSERT INTO roast_quotes(user_uid, user_name, text, created_at, score, reason)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM roast_quotes WHERE user_uid = ? AND text = ? AND created_at = ?
            )
            """,
            transform=lambda r: (
                r["user_uid"],
                r["user_name"],
                r["text"],
                r["created_at"],
                r["score"],
                r["reason"],
                r["user_uid"],
                r["text"],
                r["created_at"],
            ),
        )

        report.counts["roast_optout"] = _copy_rows(
            src,
            dst,
            "roast_optout",
            "SELECT user_uid FROM roast_optout",
            "INSERT OR IGNORE INTO roast_optout(user_uid) VALUES (?)",
        )

        report.counts["ingested_files"] = _copy_rows(
            src,
            dst,
            "ingested_files",
            "SELECT key, name, kind, result, ingested_at FROM ingested_files",
            "INSERT OR IGNORE INTO ingested_files(key, name, kind, result, ingested_at) VALUES (?, ?, ?, ?, ?)",
        )

        if v1_config_path and v1_config_path.is_file():
            raw = json.loads(v1_config_path.read_text(encoding="utf-8"))
            settings = dst.get_settings()
            _apply_v1_config(raw, settings, report)
            dst.save_settings(settings)
            report.settings_migrated = True
    finally:
        src.close()
        dst.close()

    return report


def _apply_v1_config(raw: dict[str, Any], settings: AppSettings, report: MigrationReport) -> None:
    """Extract non-secret fields from v1 config.json and record env var names for systemd."""
    for legacy_key, env_name in _EXTERNAL_ENV_MAPPING.items():
        val = raw.get(legacy_key)
        if isinstance(val, str) and val.strip() and env_name not in report.required_env_keys:
            report.required_env_keys.append(env_name)

    if isinstance(raw.get("botNickname"), str) and raw["botNickname"].strip():
        settings.bot_nickname = raw["botNickname"].strip()
    if isinstance(raw.get("defaultVolume"), (int, float)):
        settings.default_volume = max(0.0, min(100.0, float(raw["defaultVolume"])))

    if isinstance(raw.get("llmUrl"), str) and raw["llmUrl"].strip():
        url = raw["llmUrl"].strip().rstrip("/")
        settings.llm.primary_url = url if url.endswith("/v1") else f"{url}/v1"
    if isinstance(raw.get("llmModel"), str) and raw["llmModel"].strip():
        settings.llm.primary_model = raw["llmModel"].strip()
    if isinstance(raw.get("llmFallbackUrl"), str) and raw["llmFallbackUrl"].strip():
        url = raw["llmFallbackUrl"].strip().rstrip("/")
        settings.llm.fallback_url = url if url.endswith("/v1") else f"{url}/v1"
    if isinstance(raw.get("llmFallbackModel"), str) and raw["llmFallbackModel"].strip():
        settings.llm.fallback_model = raw["llmFallbackModel"].strip()
    if isinstance(raw.get("analystEnabled"), bool):
        settings.llm.analyst_enabled = raw["analystEnabled"]
    if isinstance(raw.get("analystModel"), str) and raw["analystModel"].strip():
        settings.llm.analyst_model = raw["analystModel"].strip()
    if isinstance(raw.get("embeddingUrl"), str) and raw["embeddingUrl"].strip():
        url = raw["embeddingUrl"].strip().rstrip("/")
        settings.llm.embedding_url = url if url.endswith("/v1") else f"{url}/v1"
    if isinstance(raw.get("embeddingModel"), str) and raw["embeddingModel"].strip():
        settings.llm.embedding_model = raw["embeddingModel"].strip()

    if isinstance(raw.get("sttUrl"), str) and raw["sttUrl"].strip():
        settings.voice.whisper_url = raw["sttUrl"].strip().rstrip("/")
    if isinstance(raw.get("duckMusicVolume"), (int, float)):
        settings.voice.duck_volume = max(0.0, min(100.0, float(raw["duckMusicVolume"])))
    if isinstance(raw.get("wakeWords"), list):
        words = [str(w).strip().lower() for w in raw["wakeWords"] if str(w).strip()]
        if words:
            settings.voice.wake_words = words
    if isinstance(raw.get("radioEnabled"), bool):
        settings.radio.enabled = raw["radioEnabled"]
    empty_stop = raw.get("emptyChannelStopSeconds", raw.get("empty_channel_stop_seconds"))
    if isinstance(empty_stop, (int, float)) and not isinstance(empty_stop, bool):
        settings.radio.empty_channel_stop_sec = max(-1, min(3600, int(empty_stop)))
    auto_follow_val = raw.get("autoFollowEnabled", raw.get("auto_follow_enabled"))
    if isinstance(auto_follow_val, bool):
        settings.auto_follow = auto_follow_val
    if isinstance(raw.get("roastEnabled"), bool):
        settings.roast.enabled = raw["roastEnabled"]
    if isinstance(raw.get("mcpEnabled"), bool):
        settings.mcp.enabled = raw["mcpEnabled"]

    rights_raw = raw.get("rights")
    if isinstance(rights_raw, dict):
        _migrate_v1_rights(rights_raw, settings)


def _dedup_extend(target: list[str], items: list[str]) -> list[str]:
    seen = set(target)
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            target.append(s)
    return target


def _migrate_v1_rights(rights_raw: dict[str, Any], settings: AppSettings) -> None:
    """Translate v1 `rights` (superAdminUids + numeric serverGroups rules) into v2 `RightsSettings`."""
    super_uids = rights_raw.get("superAdminUids")
    if isinstance(super_uids, list):
        settings.rights.admin_uids = _dedup_extend([], [str(u) for u in super_uids])

    rules = rights_raw.get("rules")
    if not isinstance(rules, list):
        return

    admin_sgids: list[str] = []
    analyst_sgids: list[str] = []
    dj_sgids: list[str] = []
    member_sgids: list[str] = []
    org_sgids: list[str] = []
    restricted_sgids: list[str] = []
    classified_sgids: list[str] = []

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        match = rule.get("match")
        if not isinstance(match, dict):
            continue
        sgids_raw = match.get("serverGroups")
        if not isinstance(sgids_raw, list):
            continue
        sgids = [str(g).strip() for g in sgids_raw if str(g).strip()]
        if not sgids:
            continue
        allow = {str(a).strip() for a in (rule.get("allow") or []) if str(a).strip()}
        if not allow:
            continue

        if "@admin" in allow:
            _dedup_extend(admin_sgids, sgids)
        if "@analyst" in allow:
            _dedup_extend(analyst_sgids, sgids)
        if "@dj" in allow:
            _dedup_extend(dj_sgids, sgids)
        if rule.get("name") != "guest":
            _dedup_extend(member_sgids, sgids)

        if "@doctrine_restricted" in allow or "@admin" in allow:
            _dedup_extend(org_sgids, sgids)
        if "@doctrine_confidential" in allow or "@admin" in allow:
            _dedup_extend(restricted_sgids, sgids)
        if "@doctrine_secret" in allow or "@admin" in allow:
            _dedup_extend(classified_sgids, sgids)

    if admin_sgids:
        settings.rights.admin_server_groups = admin_sgids
    if analyst_sgids:
        settings.rights.analyst_server_groups = analyst_sgids
    if dj_sgids:
        settings.rights.dj_server_groups = dj_sgids
    if member_sgids:
        settings.rights.member_server_groups = member_sgids
    if org_sgids:
        settings.rights.classification_groups["org"] = org_sgids
    if restricted_sgids:
        settings.rights.classification_groups["restricted"] = restricted_sgids
    if classified_sgids:
        settings.rights.classification_groups["classified"] = classified_sgids
