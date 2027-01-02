"""Thread-safe SQLite database store for Moneypenny v2.

All queries are strictly parameterized. Passwords use Argon2id, with transparent
verification & automatic rehash upgrade for bcrypt hashes migrated from v1.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import statistics
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from moneypenny.config import AppSettings
from moneypenny.db.hybrid import (
    Float16VectorCache,
    HybridHit,
    cosine_top_k,
    is_temporally_valid,
    pack_vector,
    rrf_merge,
    sanitize_fts_query,
)

SCHEMA_VERSION = 2
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"
_ARGON2 = PasswordHasher()

_INGEST_TABLE_INFO_SQL: dict[str, str] = {
    "economy_terminal_snapshots": "PRAGMA table_info(economy_terminal_snapshots)",
    "user_ships": "PRAGMA table_info(user_ships)",
    "logistics_jobs": "PRAGMA table_info(logistics_jobs)",
}


def _now_ts() -> int:
    return int(time.time())


def _ingest_table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    sql = _INGEST_TABLE_INFO_SQL.get(table)
    if sql is None:
        return set()
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return set()
    return {str(r[1]) for r in rows}


def ensure_ingest_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add columns and tables required by the Vision OCR ingest pipeline."""
    econ_cols = _ingest_table_columns(conn, "economy_terminal_snapshots")
    if econ_cols and "batch_id" not in econ_cols:
        conn.execute("ALTER TABLE economy_terminal_snapshots ADD COLUMN batch_id TEXT")
    if econ_cols and "ingest_job_id" not in econ_cols:
        conn.execute("ALTER TABLE economy_terminal_snapshots ADD COLUMN ingest_job_id INTEGER")

    ship_cols = _ingest_table_columns(conn, "user_ships")
    if ship_cols and "source" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN source TEXT")
    if ship_cols and "hull_status" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN hull_status TEXT")
    if ship_cols and "last_seen_location" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN last_seen_location TEXT")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ingest_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT,
            owner_key TEXT NOT NULL,
            source_channel TEXT,
            file_path TEXT NOT NULL,
            screenshot_sha256 TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            detected_kind TEXT,
            environment TEXT,
            classifier_conf REAL,
            flags_json TEXT,
            raw_json TEXT,
            canonical_json TEXT,
            error_message TEXT,
            reviewed_by TEXT,
            reviewed_at TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_status ON ingest_jobs(status);
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_sha ON ingest_jobs(screenshot_sha256);
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_batch ON ingest_jobs(batch_id);

        CREATE TABLE IF NOT EXISTS logistics_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_type TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            priority TEXT NOT NULL DEFAULT 'NORMAL',
            work_order_id INTEGER,
            ingest_job_id INTEGER,
            commodity TEXT,
            qty_scu REAL,
            origin_terminal TEXT,
            destination_terminal TEXT,
            payout_auec REAL,
            min_cargo_scu INTEGER,
            max_box_size_scu REAL,
            notes TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE INDEX IF NOT EXISTS idx_logistics_jobs_ingest ON logistics_jobs(ingest_job_id);
        """
    )

    logistics_cols = _ingest_table_columns(conn, "logistics_jobs")
    if logistics_cols and "max_box_size_scu" not in logistics_cols:
        conn.execute("ALTER TABLE logistics_jobs ADD COLUMN max_box_size_scu REAL")


def hash_password(password: str) -> str:
    return _ARGON2.hash(password)


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """Verify password; returns `(ok, needs_rehash_to_argon2id)`."""
    if stored_hash.startswith("$argon2"):
        try:
            _ARGON2.verify(stored_hash, password)
            return True, _ARGON2.check_needs_rehash(stored_hash)
        except VerifyMismatchError:
            return False, False
    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        ok = bcrypt.checkpw(password.encode("utf-8"), stored_hash.encode("utf-8"))
        return ok, ok
    return False, False


class Database:
    def __init__(self, path: Path | str, *, session_secret: str = "") -> None:
        self.path = Path(path)
        self._session_secret = session_secret
        self._is_memory = str(path) == ":memory:"
        if not self._is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name == "posix":
                if self.path.parent.resolve() != Path(tempfile.gettempdir()).resolve():
                    os.chmod(self.path.parent, 0o700)
                if not self.path.exists():
                    fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                    os.close(fd)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._doctrine_vec_cache = Float16VectorCache()
        self._kg_vec_cache = Float16VectorCache()
        self._init_schema()
        self._chmod_db_files()

    def _chmod_db_files(self) -> None:
        if self._is_memory or os.name != "posix":
            return
        for candidate in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            if candidate.exists():
                os.chmod(candidate, 0o600)

    def _hash_session_token(self, token: str) -> str:
        if self._session_secret:
            return hmac.new(
                self._session_secret.encode("utf-8"),
                token.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _ensure_additive_columns(self) -> None:
        for table in ("doctrine_docs", "doctrine_chunks"):
            cols = {str(r[1]) for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if cols and "valid_from" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN valid_from TEXT")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS economy_patch_baselines (
                kind TEXT NOT NULL,
                entity_key TEXT NOT NULL,
                patch_label TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (kind, entity_key)
            )
            """
        )

    def _init_schema(self) -> None:
        sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(sql)
            self._conn.execute(
                "INSERT OR IGNORE INTO schema_meta(version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, _now_ts()),
            )
            self._ensure_additive_columns()
            ensure_ingest_schema(self._conn)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── Settings (versioned typed JSON in SQLite; zero secrets) ──────────────

    def get_settings(self) -> AppSettings:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM settings WHERE key = ?",
                ("app_settings",),
            ).fetchone()
        if row is None:
            return AppSettings()
        raw_obj = json.loads(row["data_json"])
        if isinstance(raw_obj, dict):
            radio_obj = raw_obj.get("radio")
            if not isinstance(radio_obj, dict) or "empty_channel_stop_sec" not in radio_obj:
                settings = AppSettings.model_validate(raw_obj)
                settings.auto_follow = True
                settings.radio.empty_channel_stop_sec = 10
                self.save_settings(settings)
                return settings
        return AppSettings.model_validate(raw_obj)

    def save_settings(self, settings: AppSettings) -> int:
        payload = settings.model_dump_json()
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                "SELECT version FROM settings WHERE key = ?",
                ("app_settings",),
            ).fetchone()
            next_ver = (int(row["version"]) + 1) if row else 1
            self._conn.execute(
                """
                INSERT INTO settings(key, version, data_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    version = excluded.version,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                ("app_settings", next_ver, payload, now),
            )
            self._conn.commit()
            return next_ver

    # ── Users, Auth, Sessions & Audit ────────────────────────────────────────

    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            return int(row["n"])

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "member",
        ts_nickname: str | None = None,
        actor_id: str | None = None,
        actor_username: str | None = None,
    ) -> dict[str, Any]:
        uid = str(uuid.uuid4())
        now = _now_ts()
        pw_hash = hash_password(password)
        ts_nick = ts_nickname.strip() if ts_nickname and ts_nickname.strip() else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO users(id, username, password_hash, role, ts_nickname, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, username.strip(), pw_hash, role, ts_nick, now, now),
            )
            self._audit_unlocked(actor_id, actor_username, uid, username.strip(), f"create_user:{role}")
            self._conn.commit()
        return {
            "id": uid,
            "username": username.strip(),
            "role": role,
            "ts_nickname": ts_nick,
            "created_at": now,
        }

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, username, role, ts_nickname, created_at, updated_at FROM users ORDER BY username"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_user(self, user_id: str, *, actor_id: str | None = None, actor_username: str | None = None) -> bool:
        with self._lock:
            target = self._conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                return False
            self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self._audit_unlocked(actor_id, actor_username, user_id, target["username"], "delete_user")
            self._conn.commit()
            return True

    def reset_user_password(
        self,
        user_id: str,
        new_password: str,
        *,
        actor_id: str | None = None,
        actor_username: str | None = None,
        keep_session_id: str | None = None,
    ) -> bool:
        if len(new_password) < 8:
            raise ValueError("Password must be at least 8 characters")
        pw_hash = hash_password(new_password)
        now = _now_ts()
        with self._lock:
            target = self._conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                return False
            self._conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (pw_hash, now, user_id),
            )
            if keep_session_id:
                self._conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND id != ?",
                    (user_id, keep_session_id),
                )
            else:
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            self._audit_unlocked(actor_id, actor_username, user_id, target["username"], "reset_password")
            self._conn.commit()
            return True

    def authenticate_user(self, username: str, password: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, password_hash, role, ts_nickname FROM users WHERE username = ?",
                (username.strip(),),
            ).fetchone()
        if row is None:
            return None
        ok, needs_rehash = verify_password(password, row["password_hash"])
        if not ok:
            return None
        if needs_rehash:
            new_hash = hash_password(password)
            with self._lock:
                self._conn.execute(
                    "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                    (new_hash, _now_ts(), row["id"]),
                )
                self._conn.commit()
        return {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "ts_nickname": row["ts_nickname"],
        }

    def create_session(self, user_id: str, ttl_seconds: int = 86400 * 7) -> dict[str, Any]:
        raw_token = secrets.token_urlsafe(32)
        stored_id = self._hash_session_token(raw_token)
        csrf = secrets.token_urlsafe(32)
        now = _now_ts()
        exp = now + ttl_seconds
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions(id, user_id, csrf_token, created_at, expires_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (stored_id, user_id, csrf, now, exp, now),
            )
            self._conn.commit()
        return {"id": raw_token, "user_id": user_id, "csrf_token": csrf, "expires_at": exp}

    def get_session(self, session_token: str) -> dict[str, Any] | None:
        stored_id = self._hash_session_token(session_token)
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.id AS session_id, s.csrf_token, s.expires_at,
                       u.id AS user_id, u.username, u.role, u.ts_nickname
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.id = ?
                """,
                (stored_id,),
            ).fetchone()
            if row is None:
                return None
            if int(row["expires_at"]) <= now:
                self._conn.execute("DELETE FROM sessions WHERE id = ?", (stored_id,))
                self._conn.commit()
                return None
            self._conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, stored_id))
            self._conn.commit()
            return dict(row)

    def delete_session(self, session_id_or_token: str) -> None:
        hashed = self._hash_session_token(session_id_or_token)
        with self._lock:
            self._conn.execute(
                "DELETE FROM sessions WHERE id = ? OR id = ?",
                (session_id_or_token, hashed),
            )
            self._conn.commit()

    def _audit_unlocked(
        self,
        actor_id: str | None,
        actor_username: str | None,
        target_id: str | None,
        target_username: str | None,
        action: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO user_audit(timestamp, actor_id, actor_username, target_user_id, target_username, action)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_now_ts(), actor_id, actor_username, target_id, target_username, action),
        )

    # ── Music, Playlists, Ratings, History, Blacklist ────────────────────────

    def record_play(self, song_id: str, song_name: str, artist: str, album: str, platform: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO play_history(song_id, song_name, artist, album, platform)
                VALUES (?, ?, ?, ?, ?)
                """,
                (song_id, song_name, artist, album, platform),
            )
            self._conn.commit()

    def recent_plays(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, song_id, song_name, artist, album, platform, played_at "
                "FROM play_history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_playlist(self, name: str, description: str = "", created_by: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO playlists(name, description, created_by, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), description.strip(), created_by, _now_ts()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_playlists(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.id, p.name, p.description, p.created_by, p.created_at,
                       COUNT(pt.track_key) AS track_count
                FROM playlists p
                LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
                GROUP BY p.id
                ORDER BY p.name
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def add_playlist_track(
        self,
        playlist_id: int,
        track_key: str,
        title: str,
        artist: str,
        platform: str,
        source: str,
    ) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM playlist_tracks WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()
            pos = int(row["next_pos"])
            self._conn.execute(
                """
                INSERT INTO playlist_tracks(playlist_id, position, track_key, title, artist, platform, source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (playlist_id, pos, track_key, title, artist, platform, source),
            )
            self._conn.commit()
            return pos

    def get_playlist_by_name(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, name, description, created_by, created_at FROM playlists WHERE name = ? COLLATE NOCASE",
                (name.strip(),),
            ).fetchone()
        return dict(row) if row else None

    def get_playlist_tracks(self, playlist_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT position, track_key, title, artist, platform, source
                FROM playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC
                """,
                (playlist_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def remove_playlist_track(self, playlist_id: int, position_or_query: str) -> bool:
        q = position_or_query.strip()
        if not q:
            return False
        with self._lock:
            if q.isdigit():
                # 1-based user index or 0-based position fallback
                idx = int(q)
                cur = self._conn.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ? AND position = ?",
                    (playlist_id, idx - 1 if idx >= 1 else 0),
                )
                if cur.rowcount == 0:
                    cur = self._conn.execute(
                        "DELETE FROM playlist_tracks WHERE playlist_id = ? AND position = ?",
                        (playlist_id, idx),
                    )
            else:
                like = f"%{q}%"
                cur = self._conn.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ? AND (track_key = ? OR title LIKE ?)",
                    (playlist_id, q, like),
                )
            if cur.rowcount == 0:
                return False
            # Resequence positions cleanly 0..N-1
            rem = self._conn.execute(
                "SELECT track_key, title, artist, platform, source FROM playlist_tracks "
                "WHERE playlist_id = ? ORDER BY position ASC",
                (playlist_id,),
            ).fetchall()
            self._conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
            for pos, r in enumerate(rem):
                self._conn.execute(
                    "INSERT INTO playlist_tracks(playlist_id, position, track_key, title, artist, platform, source) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (playlist_id, pos, r["track_key"], r["title"], r["artist"], r["platform"], r["source"]),
                )
            self._conn.commit()
            return True

    def delete_playlist(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM playlists WHERE name = ? COLLATE NOCASE", (name.strip(),))
            self._conn.commit()
            return cur.rowcount > 0

    def rate_track(self, track_key: str, rater: str, stars: int) -> tuple[float, int]:
        stars = max(1, min(5, int(stars)))
        now = _now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO track_ratings(track_key, rater, stars, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(track_key, rater) DO UPDATE SET stars = excluded.stars, updated_at = excluded.updated_at
                """,
                (track_key, rater, stars, now),
            )
            agg = self._conn.execute(
                "SELECT AVG(stars) AS avg_stars, COUNT(*) AS cnt FROM track_ratings WHERE track_key = ?",
                (track_key,),
            ).fetchone()
            avg = float(agg["avg_stars"] or 0.0)
            cnt = int(agg["cnt"] or 0)
            self._conn.execute(
                """
                INSERT INTO track_tags(track_key, rating_avg, rating_count, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(track_key) DO UPDATE SET
                    rating_avg = excluded.rating_avg,
                    rating_count = excluded.rating_count,
                    updated_at = excluded.updated_at
                """,
                (track_key, avg, cnt, now),
            )
            self._conn.commit()
            return avg, cnt

    def unrate_track(self, track_key: str, rater: str) -> tuple[bool, float, int]:
        now = _now_ts()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM track_ratings WHERE track_key = ? AND rater = ?",
                (track_key, rater),
            )
            removed = cur.rowcount > 0
            agg = self._conn.execute(
                "SELECT AVG(stars) AS avg_stars, COUNT(*) AS cnt FROM track_ratings WHERE track_key = ?",
                (track_key,),
            ).fetchone()
            cnt = int(agg["cnt"] or 0)
            avg = float(agg["avg_stars"] or 0.0) if cnt > 0 else 0.0
            self._conn.execute(
                """
                UPDATE track_tags
                SET rating_avg = ?, rating_count = ?, updated_at = ?
                WHERE track_key = ?
                """,
                (avg if cnt > 0 else None, cnt, now, track_key),
            )
            self._conn.commit()
            return removed, avg, cnt

    def seed_embedded_track_tags(
        self,
        track_key: str,
        *,
        genre: str = "",
        bpm: int | None = None,
        musical_key: str = "",
    ) -> None:
        g_val = genre.strip() or None
        k_val = musical_key.strip() or None
        b_val = int(bpm) if bpm and bpm > 0 else None
        if not (g_val or k_val or b_val):
            return
        now = _now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO track_tags(track_key, genre, musical_key, bpm, source, updated_at)
                VALUES (?, ?, ?, ?, 'embedded', ?)
                ON CONFLICT(track_key) DO UPDATE SET
                    genre = CASE WHEN track_tags.genre IS NULL OR TRIM(track_tags.genre) = ''
                                 THEN excluded.genre ELSE track_tags.genre END,
                    musical_key = CASE WHEN track_tags.musical_key IS NULL OR TRIM(track_tags.musical_key) = ''
                                       THEN excluded.musical_key ELSE track_tags.musical_key END,
                    bpm = CASE WHEN track_tags.bpm IS NULL OR track_tags.bpm <= 0
                               THEN excluded.bpm ELSE track_tags.bpm END,
                    source = COALESCE(track_tags.source, 'embedded'),
                    updated_at = excluded.updated_at
                """,
                (track_key, g_val, k_val, b_val, now),
            )
            self._conn.commit()

    def upsert_track_tags(self, track_key: str, **fields: Any) -> None:
        now = _now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO track_tags(
                    track_key, genre, subgenre, mood, musical_key, key_scale, bpm,
                    energy, danceability, bumper, bumper_kind, ops_scope, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(track_key) DO UPDATE SET
                    genre = COALESCE(excluded.genre, track_tags.genre),
                    subgenre = COALESCE(excluded.subgenre, track_tags.subgenre),
                    mood = COALESCE(excluded.mood, track_tags.mood),
                    musical_key = COALESCE(excluded.musical_key, track_tags.musical_key),
                    key_scale = COALESCE(excluded.key_scale, track_tags.key_scale),
                    bpm = COALESCE(excluded.bpm, track_tags.bpm),
                    energy = COALESCE(excluded.energy, track_tags.energy),
                    danceability = COALESCE(excluded.danceability, track_tags.danceability),
                    bumper = COALESCE(excluded.bumper, track_tags.bumper),
                    bumper_kind = COALESCE(excluded.bumper_kind, track_tags.bumper_kind),
                    ops_scope = COALESCE(excluded.ops_scope, track_tags.ops_scope),
                    source = COALESCE(excluded.source, track_tags.source),
                    updated_at = excluded.updated_at
                """,
                (
                    track_key,
                    fields.get("genre"),
                    fields.get("subgenre"),
                    fields.get("mood"),
                    fields.get("musical_key"),
                    fields.get("key_scale"),
                    fields.get("bpm"),
                    fields.get("energy"),
                    fields.get("danceability"),
                    int(fields.get("bumper", 0)),
                    fields.get("bumper_kind"),
                    fields.get("ops_scope"),
                    fields.get("source"),
                    now,
                ),
            )
            self._conn.commit()

    def get_track_tags(self, track_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM track_tags WHERE track_key = ?", (track_key,)).fetchone()
        return dict(row) if row else None

    def list_all_track_tags(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM track_tags").fetchall()
        return [dict(r) for r in rows]

    def search_track_keys_by_tags(self, query: str, *, limit: int = 80) -> list[str]:
        """Phrase match on genre, subgenre, or mood requiring EVERY meaningful token to hit.

        Tokens < 3 chars and filler words are dropped (so "lo-fi beats" returns [] and
        falls through to title/filename search). Bumper rows are always excluded.
        """
        filler = {"the", "and", "for", "with", "beats", "music", "song", "songs", "track", "tracks", "mix", "radio"}
        raw_tokens = [tok.strip(".,!?;:\"'()[]{}").lower() for tok in query.split()]
        tokens = [t for t in raw_tokens if len(t) >= 3 and t not in filler]
        if not tokens:
            return []

        with self._lock:
            rows = self._conn.execute(
                "SELECT track_key, genre, subgenre, mood FROM track_tags WHERE bumper = 0"
            ).fetchall()

        matched: list[str] = []
        cap = max(1, min(limit, 80))
        for r in rows:
            fields = (
                str(r["genre"] or "").lower(),
                str(r["subgenre"] or "").lower(),
                str(r["mood"] or "").lower(),
            )
            if all(any(tok in f for f in fields) for tok in tokens):
                matched.append(str(r["track_key"]))
                if len(matched) >= cap:
                    break
        return matched

    def blacklist_add(
        self,
        track_key: str,
        *,
        platform: str = "",
        name: str = "",
        artist: str = "",
        reason: str = "",
        created_by: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO playback_blacklist(track_key, platform, name, artist, reason, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(track_key) DO UPDATE SET reason = excluded.reason, created_at = excluded.created_at
                """,
                (track_key, platform, name, artist, reason, created_by, _now_ts()),
            )
            self._conn.commit()

    def blacklist_remove(self, track_key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM playback_blacklist WHERE track_key = ?", (track_key,))
            self._conn.commit()
            return cur.rowcount > 0

    def blacklist_remove_flexible(self, target: str) -> str | None:
        q = target.strip()
        if not q:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT track_key, name FROM playback_blacklist WHERE track_key = ?",
                (q,),
            ).fetchone()
            if row is None:
                row = self._conn.execute(
                    "SELECT track_key, name FROM playback_blacklist WHERE LOWER(COALESCE(name, '')) = LOWER(?) LIMIT 1",
                    (q,),
                ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM playback_blacklist WHERE track_key = ?", (row["track_key"],))
            self._conn.commit()
            return str(row["name"] or row["track_key"])

    def upsert_yt_saved(
        self,
        video_id: str,
        path: str,
        title: str,
        artist: str = "",
        duration: int | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO yt_saved(video_id, path, title, artist, duration, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    path = excluded.path,
                    title = excluded.title,
                    artist = excluded.artist,
                    duration = excluded.duration
                """,
                (video_id, path, title, artist, duration, _now_ts()),
            )
            self._conn.commit()

    def get_yt_saved(self, video_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT video_id, path, title, artist, duration, created_at FROM yt_saved WHERE video_id = ?",
                (video_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_yt_saved(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT video_id, path, title, artist, duration, created_at "
                "FROM yt_saved ORDER BY created_at DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_blacklisted(self, track_key: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM playback_blacklist WHERE track_key = ?", (track_key,)).fetchone()
        return row is not None

    def list_blacklist(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM playback_blacklist ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    # ── Doctrine RAG (FTS5 + Vector Hybrid, Rank-Filtered Before Scoring) ────

    def replace_doctrine_doc(
        self,
        *,
        source: str,
        title: str,
        classification: str,
        tags: str,
        valid_until: str | None,
        valid_from: str | None = None,
        content_sha256: str,
        total_bytes: int,
        chunks: list[dict[str, Any]],
    ) -> int:
        now = _now_ts()
        with self._lock:
            self._conn.execute("DELETE FROM doctrine_chunks WHERE source = ?", (source,))
            self._conn.execute(
                """
                INSERT INTO doctrine_docs(
                    source, title, classification, tags, valid_from, valid_until,
                    content_sha256, chunks, bytes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    title = excluded.title,
                    classification = excluded.classification,
                    tags = excluded.tags,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until,
                    content_sha256 = excluded.content_sha256,
                    chunks = excluded.chunks,
                    bytes = excluded.bytes,
                    updated_at = excluded.updated_at
                """,
                (
                    source,
                    title,
                    classification.lower(),
                    tags,
                    valid_from,
                    valid_until,
                    content_sha256,
                    len(chunks),
                    total_bytes,
                    now,
                ),
            )
            for idx, ch in enumerate(chunks):
                blob, dim = pack_vector(ch.get("embedding"))
                self._conn.execute(
                    """
                    INSERT INTO doctrine_chunks(
                        source, chunk_index, heading, classification, tags,
                        valid_from, valid_until, content, embedding, embed_dim
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source,
                        idx,
                        ch.get("heading", ""),
                        classification.lower(),
                        tags,
                        valid_from,
                        valid_until,
                        ch["content"],
                        blob,
                        dim,
                    ),
                )
            self._doctrine_vec_cache.invalidate()
            self._conn.commit()
            return len(chunks)

    def delete_doctrine_doc(self, source: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM doctrine_docs WHERE source = ?", (source,))
            self._doctrine_vec_cache.invalidate()
            self._conn.commit()
            return cur.rowcount > 0

    def list_doctrine_docs(self, allowed_classifications: set[str] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if allowed_classifications is None:
                rows = self._conn.execute("SELECT * FROM doctrine_docs ORDER BY source").fetchall()
            else:
                if not allowed_classifications:
                    return []
                allowed_json = json.dumps(sorted(c.lower() for c in allowed_classifications))
                rows = self._conn.execute(
                    """
                    SELECT * FROM doctrine_docs
                    WHERE classification IN (SELECT value FROM json_each(?))
                    ORDER BY source
                    """,
                    (allowed_json,),
                ).fetchall()
        return [dict(r) for r in rows]

    def search_doctrine_hybrid(
        self,
        query: str,
        *,
        allowed_classifications: set[str],
        query_embedding: list[float] | None = None,
        top_k: int = 6,
        rrf_k: int = 60,
        ref_date: str | None = None,
    ) -> list[HybridHit]:
        """Rank-gated hybrid FTS5 BM25 + float16 dense cosine search with RRF merge.

        Security invariant: chunks outside `allowed_classifications` (and inactive
        `valid_from` / expired `valid_until`) are filtered BEFORE BM25 or cosine
        scoring, so restricted or stale text never leaks.
        """
        if not allowed_classifications:
            return []
        allowed_set = {c.lower() for c in allowed_classifications}
        allowed_json = json.dumps(sorted(allowed_set))

        fts_q = sanitize_fts_query(query)
        bm25_ids: list[int] = []
        payloads: dict[int, dict[str, Any]] = {}

        with self._lock:
            if fts_q:
                rows = self._conn.execute(
                    """
                    SELECT c.id, c.source, c.chunk_index, c.heading, c.classification,
                           c.tags, c.valid_from, c.valid_until, c.content, bm25(doctrine_chunks_fts) AS rank
                    FROM doctrine_chunks_fts
                    JOIN doctrine_chunks c ON c.id = doctrine_chunks_fts.rowid
                    WHERE doctrine_chunks_fts MATCH ?
                      AND c.classification IN (SELECT value FROM json_each(?))
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (fts_q, allowed_json, top_k * 4),
                ).fetchall()
                for r in rows:
                    if not is_temporally_valid(r["valid_from"], r["valid_until"], ref_date):
                        continue
                    rid = int(r["id"])
                    bm25_ids.append(rid)
                    payloads[rid] = dict(r)

            vec_ids: list[int] = []
            if query_embedding is not None:
                if not self._doctrine_vec_cache.built:
                    all_vrows = self._conn.execute(
                        "SELECT id, embedding, embed_dim, classification, valid_from, valid_until "
                        "FROM doctrine_chunks WHERE embed_dim > 0"
                    ).fetchall()
                    self._doctrine_vec_cache.build(
                        [
                            (
                                int(r["id"]),
                                r["embedding"],
                                int(r["embed_dim"]),
                                (str(r["classification"]).lower(), r["valid_from"], r["valid_until"]),
                            )
                            for r in all_vrows
                        ]
                    )
                ranked = self._doctrine_vec_cache.top_k(
                    query_embedding,
                    top_k * 4,
                    predicate=lambda m: m[0] in allowed_set and is_temporally_valid(m[1], m[2], ref_date),
                )
                vec_ids = [rid for rid, _ in ranked]
                missing = [rid for rid in vec_ids if rid not in payloads]
                if missing:
                    mrows = self._conn.execute(
                        """
                        SELECT id, source, chunk_index, heading, classification, tags, valid_from, valid_until, content
                        FROM doctrine_chunks
                        WHERE id IN (SELECT value FROM json_each(?))
                          AND classification IN (SELECT value FROM json_each(?))
                        """,
                        (json.dumps(missing), allowed_json),
                    ).fetchall()
                    for r in mrows:
                        if is_temporally_valid(r["valid_from"], r["valid_until"], ref_date):
                            payloads[int(r["id"])] = dict(r)

        return rrf_merge(bm25_ids, vec_ids, payloads, rrf_k=rrf_k, limit=top_k)

    # ── User Memory & Temporal KG (FTS5 + Vector Hybrid) ─────────────────────

    def add_user_memory(self, user_uid: str, fact: str, embedding: list[float] | None = None) -> int:
        blob, dim = pack_vector(embedding)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO user_memory(user_uid, fact, embedding, embed_dim, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_uid, fact.strip(), blob, dim, _now_ts()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def delete_user_memory(self, user_uid: str, id_or_query: str) -> int:
        q = id_or_query.strip()
        if not q:
            return 0
        with self._lock:
            if q.lower() == "all":
                cur = self._conn.execute("DELETE FROM user_memory WHERE user_uid = ?", (user_uid,))
            elif q.isdigit():
                cur = self._conn.execute(
                    "DELETE FROM user_memory WHERE user_uid = ? AND id = ?",
                    (user_uid, int(q)),
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM user_memory WHERE user_uid = ? AND fact LIKE ?",
                    (user_uid, f"%{q}%"),
                )
            self._conn.commit()
            return int(cur.rowcount)

    def search_user_memory(
        self,
        user_uid: str,
        query: str = "",
        *,
        query_embedding: list[float] | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        fts_q = sanitize_fts_query(query)
        with self._lock:
            if not fts_q and query_embedding is None:
                rows = self._conn.execute(
                    "SELECT id, user_uid, fact, created_at FROM user_memory WHERE user_uid = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (user_uid, limit),
                ).fetchall()
                return [dict(r) for r in rows]

            bm25_ids: list[int] = []
            payloads: dict[int, dict[str, Any]] = {}
            if fts_q:
                rows = self._conn.execute(
                    """
                    SELECT m.id, m.user_uid, m.fact, m.created_at
                    FROM user_memory_fts
                    JOIN user_memory m ON m.id = user_memory_fts.rowid
                    WHERE user_memory_fts MATCH ? AND m.user_uid = ?
                    ORDER BY bm25(user_memory_fts)
                    LIMIT ?
                    """,
                    (fts_q, user_uid, limit * 3),
                ).fetchall()
                for r in rows:
                    bm25_ids.append(int(r["id"]))
                    payloads[int(r["id"])] = dict(r)

            vec_ids: list[int] = []
            if query_embedding is not None:
                vrows = self._conn.execute(
                    "SELECT id, embedding, embed_dim FROM user_memory WHERE user_uid = ? AND embed_dim > 0",
                    (user_uid,),
                ).fetchall()
                ranked = cosine_top_k(
                    query_embedding,
                    [(int(r["id"]), r["embedding"], int(r["embed_dim"])) for r in vrows],
                    limit * 3,
                )
                vec_ids = [rid for rid, _ in ranked]
                missing = [rid for rid in vec_ids if rid not in payloads]
                if missing:
                    for r in self._conn.execute(
                        "SELECT id, user_uid, fact, created_at FROM user_memory "
                        "WHERE id IN (SELECT value FROM json_each(?))",
                        (json.dumps(missing),),
                    ).fetchall():
                        payloads[int(r["id"])] = dict(r)

        hits = rrf_merge(bm25_ids, vec_ids, payloads, limit=limit)
        return [h.payload for h in hits]

    def add_kg_fact(
        self,
        subject: str,
        fact: str,
        *,
        valid_from: str | None = None,
        valid_until: str | None = None,
        diary: str | None = None,
        created_by_uid: str | None = None,
        embedding: list[float] | None = None,
    ) -> int:
        blob, dim = pack_vector(embedding)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO kg_facts(
                    subject, fact, valid_from, valid_until, diary, created_by_uid, embedding, embed_dim, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    subject.strip(),
                    fact.strip(),
                    valid_from,
                    valid_until,
                    diary,
                    created_by_uid,
                    blob,
                    dim,
                    _now_ts(),
                ),
            )
            self._kg_vec_cache.invalidate()
            self._conn.commit()
            return int(cur.lastrowid)

    def list_embedding_rows(self) -> list[tuple[str, int, str]]:
        """Raw texts already stored for dense retrieval. Queries are not included."""
        rows: list[tuple[str, int, str]] = []
        with self._lock:
            for record in self._conn.execute("SELECT id, heading, content FROM doctrine_chunks"):
                heading = str(record["heading"] or "").strip()
                content = str(record["content"] or "")
                text = f"{heading}\n\n{content}" if heading else content
                if text.strip():
                    rows.append(("doctrine", int(record["id"]), text))
            for record in self._conn.execute("SELECT id, fact FROM user_memory"):
                fact = str(record["fact"] or "").strip()
                if fact:
                    rows.append(("memory", int(record["id"]), fact))
            for record in self._conn.execute("SELECT id, subject, fact, diary FROM kg_facts"):
                fact = str(record["fact"] or "").strip()
                subject = str(record["subject"] or "").strip()
                text = fact if record["diary"] else (f"{subject}: {fact}" if subject else fact)
                if text.strip():
                    rows.append(("kg", int(record["id"]), text))
        return rows

    def replace_embedding(self, kind: str, row_id: int, embedding: list[float]) -> bool:
        """Replace one stored vector. A missing or empty vector is not written."""
        blob, dim = pack_vector(embedding)
        if blob is None:
            return False
        if kind == "doctrine":
            sql = "UPDATE doctrine_chunks SET embedding = ?, embed_dim = ? WHERE id = ?"
            cache = self._doctrine_vec_cache
        elif kind == "memory":
            sql = "UPDATE user_memory SET embedding = ?, embed_dim = ? WHERE id = ?"
            cache = None
        elif kind == "kg":
            sql = "UPDATE kg_facts SET embedding = ?, embed_dim = ? WHERE id = ?"
            cache = self._kg_vec_cache
        else:
            return False
        with self._lock:
            cur = self._conn.execute(sql, (blob, dim, row_id))
            if cur.rowcount != 1:
                return False
            if cache is not None:
                cache.invalidate()
            self._conn.commit()
        return True

    def delete_kg_fact(self, id_or_query: str) -> int:
        q = id_or_query.strip()
        if not q:
            return 0
        with self._lock:
            if q.isdigit():
                cur = self._conn.execute("DELETE FROM kg_facts WHERE id = ?", (int(q),))
            else:
                like = f"%{q}%"
                cur = self._conn.execute(
                    "DELETE FROM kg_facts WHERE subject LIKE ? OR fact LIKE ?",
                    (like, like),
                )
            if cur.rowcount > 0:
                self._kg_vec_cache.invalidate()
            self._conn.commit()
            return int(cur.rowcount)

    def expire_kg_facts_by_subject(self, subject: str, valid_until: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE kg_facts SET valid_until = ?
                WHERE LOWER(subject) = LOWER(?) AND (valid_until IS NULL OR valid_until = '' OR valid_until > ?)
                """,
                (valid_until, subject.strip(), valid_until),
            )
            if cur.rowcount > 0:
                self._kg_vec_cache.invalidate()
            self._conn.commit()
            return int(cur.rowcount)

    def search_kg_facts(
        self,
        query: str = "",
        *,
        query_embedding: list[float] | None = None,
        limit: int = 10,
        include_expired: bool = False,
        ref_date: str | None = None,
    ) -> list[dict[str, Any]]:
        fts_q = sanitize_fts_query(query)
        with self._lock:
            if not fts_q and query_embedding is None:
                rows = self._conn.execute(
                    "SELECT id, subject, fact, valid_from, valid_until, diary, created_by_uid, created_at "
                    "FROM kg_facts ORDER BY created_at DESC LIMIT ?",
                    (limit * 2,),
                ).fetchall()
                filtered = [
                    dict(r)
                    for r in rows
                    if include_expired or is_temporally_valid(r["valid_from"], r["valid_until"], ref_date)
                ]
                return filtered[:limit]

            bm25_ids: list[int] = []
            payloads: dict[int, dict[str, Any]] = {}
            if fts_q:
                rows = self._conn.execute(
                    """
                    SELECT k.id, k.subject, k.fact, k.valid_from, k.valid_until, k.diary, k.created_by_uid, k.created_at
                    FROM kg_facts_fts
                    JOIN kg_facts k ON k.id = kg_facts_fts.rowid
                    WHERE kg_facts_fts MATCH ?
                    ORDER BY bm25(kg_facts_fts)
                    LIMIT ?
                    """,
                    (fts_q, limit * 4),
                ).fetchall()
                for r in rows:
                    if not include_expired and not is_temporally_valid(r["valid_from"], r["valid_until"], ref_date):
                        continue
                    bm25_ids.append(int(r["id"]))
                    payloads[int(r["id"])] = dict(r)

            vec_ids: list[int] = []
            if query_embedding is not None:
                if not self._kg_vec_cache.built:
                    vrows = self._conn.execute(
                        "SELECT id, embedding, embed_dim, valid_from, valid_until FROM kg_facts WHERE embed_dim > 0"
                    ).fetchall()
                    self._kg_vec_cache.build(
                        [
                            (
                                int(r["id"]),
                                r["embedding"],
                                int(r["embed_dim"]),
                                (r["valid_from"], r["valid_until"]),
                            )
                            for r in vrows
                        ]
                    )
                ranked = self._kg_vec_cache.top_k(
                    query_embedding,
                    limit * 4,
                    predicate=(
                        None
                        if include_expired
                        else (lambda m: is_temporally_valid(m[0], m[1], ref_date))
                    ),
                )
                vec_ids = [rid for rid, _ in ranked]
                missing = [rid for rid in vec_ids if rid not in payloads]
                if missing:
                    for r in self._conn.execute(
                        "SELECT id, subject, fact, valid_from, valid_until, diary, created_by_uid, created_at "
                        "FROM kg_facts WHERE id IN (SELECT value FROM json_each(?))",
                        (json.dumps(missing),),
                    ).fetchall():
                        if include_expired or is_temporally_valid(r["valid_from"], r["valid_until"], ref_date):
                            payloads[int(r["id"])] = dict(r)

        hits = rrf_merge(bm25_ids, vec_ids, payloads, limit=limit)
        return [h.payload for h in hits]

    # ── Hangars, Work Orders, Economy Cache, Roast, Ingested Files ───────────

    def upsert_hangar_profile(
        self,
        owner_key: str,
        *,
        uid: str | None = None,
        callsign: str | None = None,
        display_name: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO hangar_profiles(owner_key, uid, callsign, display_name, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(owner_key) DO UPDATE SET
                    uid = COALESCE(excluded.uid, hangar_profiles.uid),
                    callsign = COALESCE(excluded.callsign, hangar_profiles.callsign),
                    display_name = COALESCE(excluded.display_name, hangar_profiles.display_name),
                    updated_at = excluded.updated_at
                """,
                (owner_key, uid, callsign, display_name, _now_ts()),
            )
            self._conn.commit()

    def upsert_user_ship(
        self,
        owner_key: str,
        ship_id: str,
        ship_name: str,
        *,
        qty: int = 1,
        notes: str | None = None,
        catalog_matched: bool = False,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO user_ships(owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_key, ship_id) DO UPDATE SET
                    ship_name = excluded.ship_name,
                    qty = excluded.qty,
                    notes = excluded.notes,
                    catalog_matched = excluded.catalog_matched,
                    updated_at = excluded.updated_at
                """,
                (owner_key, ship_id, ship_name, qty, notes, int(catalog_matched), _now_ts()),
            )
            self._conn.commit()

    def list_fleet(self, owner_query: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if owner_query:
                like = f"%{owner_query.strip()}%"
                rows = self._conn.execute(
                    """
                    SELECT s.owner_key, COALESCE(p.display_name, p.callsign, s.owner_key) AS owner_name,
                           s.ship_id, s.ship_name, s.qty, s.notes, s.catalog_matched
                    FROM user_ships s
                    LEFT JOIN hangar_profiles p ON p.owner_key = s.owner_key
                    WHERE s.owner_key LIKE ? OR p.callsign LIKE ? OR p.display_name LIKE ? OR s.ship_name LIKE ?
                    ORDER BY owner_name, s.ship_name
                    """,
                    (like, like, like, like),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT s.owner_key, COALESCE(p.display_name, p.callsign, s.owner_key) AS owner_name,
                           s.ship_id, s.ship_name, s.qty, s.notes, s.catalog_matched
                    FROM user_ships s
                    LEFT JOIN hangar_profiles p ON p.owner_key = s.owner_key
                    ORDER BY owner_name, s.ship_name
                    """
                ).fetchall()
        return [dict(r) for r in rows]

    def create_work_order(
        self, item_name: str, qty: int, lines: list[dict[str, Any]], created_by: str | None = None
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO work_orders(item_name, qty, lines_json, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (item_name, qty, json.dumps(lines), created_by, _now_ts()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_work_orders(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, item_name, qty, lines_json, created_by, created_at "
                "FROM work_orders ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["lines"] = json.loads(d.pop("lines_json"))
            out.append(d)
        return out

    def delete_work_order(self, wo_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM work_orders WHERE id = ?", (int(wo_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def clear_work_orders(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM work_orders")
            self._conn.commit()
            return int(cur.rowcount)

    def get_patch_baselines(self, kind: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT entity_key, patch_label, payload_json, updated_at FROM economy_patch_baselines WHERE kind = ?",
                (kind,),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
            out[str(r["entity_key"])] = {
                "patch_label": str(r["patch_label"] or ""),
                "payload": payload if isinstance(payload, dict) else {},
                "updated_at": int(r["updated_at"]),
            }
        return out

    def upsert_patch_baseline(
        self,
        kind: str,
        entity_key: str,
        patch_label: str,
        payload: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO economy_patch_baselines(kind, entity_key, patch_label, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(kind, entity_key) DO UPDATE SET
                    patch_label = excluded.patch_label,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (kind, entity_key, patch_label, json.dumps(payload), _now_ts()),
            )
            self._conn.commit()

    def cache_get(self, source: str, key: str) -> Any | None:
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                "SELECT data, expires_at FROM economy_cache WHERE source = ? AND key = ?",
                (source, key),
            ).fetchone()
        if not row or int(row["expires_at"]) <= now:
            return None
        return json.loads(row["data"])

    def cache_set(self, source: str, key: str, value: Any, ttl_seconds: int = 3600) -> None:
        raw = json.dumps(value)
        now = _now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO economy_cache(source, key, fetched_at, expires_at, bytes, data)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, key) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at,
                    bytes = excluded.bytes,
                    data = excluded.data
                """,
                (source, key, now, now + ttl_seconds, len(raw.encode("utf-8")), raw),
            )
            self._conn.commit()

    def add_roast_quote(
        self,
        user_uid: str,
        user_name: str,
        text: str,
        score: int | None = None,
        reason: str | None = None,
        max_per_user: int | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO roast_quotes(user_uid, user_name, text, created_at, score, reason) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_uid, user_name, text, _now_ts(), score, reason),
            )
            rowid = int(cur.lastrowid)
            if max_per_user is not None and max_per_user > 0 and user_uid:
                self._conn.execute(
                    """
                    DELETE FROM roast_quotes
                    WHERE user_uid = ?
                      AND id NOT IN (
                          SELECT id FROM roast_quotes WHERE user_uid = ? ORDER BY id DESC LIMIT ?
                      )
                    """,
                    (user_uid, user_uid, int(max_per_user)),
                )
            self._conn.commit()
            return rowid

    def insert_terminal_snapshot(
        self,
        *,
        source: str,
        terminal_name: str,
        snap_type: str = "commodity",
        prices: list[dict[str, Any]],
        game_version: str = "4.1",
        environment: str = "LIVE",
        id_terminal: int = 0,
        screenshot_sha256: str | None = None,
        created_by: str | None = None,
    ) -> int:
        now = _now_ts()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO economy_terminal_snapshots(
                    source, game_version, environment, id_terminal, terminal_name, type,
                    prices_json, screenshot_sha256, captured_at, received_at, status, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    game_version,
                    environment,
                    id_terminal,
                    terminal_name.strip() or "Unknown Terminal",
                    snap_type,
                    json.dumps(prices),
                    screenshot_sha256,
                    now,
                    now,
                    "active",
                    created_by,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_terminal_snapshots(self, commodity: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, source, game_version, environment, terminal_name, type,
                       prices_json, screenshot_sha256, captured_at, status, created_by,
                       batch_id, ingest_job_id
                FROM economy_terminal_snapshots
                WHERE status IN ('active', 'auto_committed', 'verified')
                ORDER BY captured_at DESC, id DESC
                LIMIT ?
                """,
                (max(1, limit * 3 if commodity else limit),),
            ).fetchall()
        q = commodity.strip().lower() if commodity else ""
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["snap_type"] = d.get("type") or "commodity"
            prices = json.loads(d.pop("prices_json") or "[]")
            if q:
                prices = [p for p in prices if q in str(p.get("commodity", "")).lower()]
                if not prices:
                    continue
            d["prices"] = prices
            out.append(d)
            if len(out) >= limit:
                break
        return out

    def list_logistics_jobs(self, status: str | None = "OPEN", limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    """
                    SELECT id, job_type, title, status, priority, work_order_id, ingest_job_id,
                           commodity, qty_scu, origin_terminal, destination_terminal,
                           payout_auec, min_cargo_scu, max_box_size_scu, notes, created_by, created_at
                    FROM logistics_jobs
                    WHERE status = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (status, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, job_type, title, status, priority, work_order_id, ingest_job_id,
                           commodity, qty_scu, origin_terminal, destination_terminal,
                           payout_auec, min_cargo_scu, max_box_size_scu, notes, created_by, created_at
                    FROM logistics_jobs
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_ingest_jobs(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    """
                    SELECT j.id, j.batch_id, j.owner_key,
                           COALESCE(u.ts_nickname, u.username, j.owner_key) AS submitter_name,
                           j.source_channel, j.file_path, j.screenshot_sha256,
                           j.status, j.detected_kind, j.environment, j.classifier_conf, j.flags_json,
                           j.raw_json, j.canonical_json, j.error_message, j.reviewed_by, j.reviewed_at,
                           j.created_at, j.updated_at
                    FROM ingest_jobs j
                    LEFT JOIN users u ON u.id = j.owner_key
                    WHERE j.status = ?
                    ORDER BY j.id DESC
                    LIMIT ?
                    """,
                    (status, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT j.id, j.batch_id, j.owner_key,
                           COALESCE(u.ts_nickname, u.username, j.owner_key) AS submitter_name,
                           j.source_channel, j.file_path, j.screenshot_sha256,
                           j.status, j.detected_kind, j.environment, j.classifier_conf, j.flags_json,
                           j.raw_json, j.canonical_json, j.error_message, j.reviewed_by, j.reviewed_at,
                           j.created_at, j.updated_at
                    FROM ingest_jobs j
                    LEFT JOIN users u ON u.id = j.owner_key
                    ORDER BY j.id DESC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            raw_flags = d.get("flags_json")
            try:
                parsed = json.loads(raw_flags) if raw_flags else []
                d["flags"] = parsed if isinstance(parsed, list) else []
            except (TypeError, json.JSONDecodeError):
                d["flags"] = []
            out.append(d)
        return out

    def cached_uex_median_prices(self) -> dict[str, float]:
        now = _now_ts()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT key, data FROM economy_cache
                WHERE source = 'uex' AND key LIKE 'uex_commodity:%' AND expires_at > ?
                """,
                (now,),
            ).fetchall()
        buckets: dict[str, list[float]] = {}
        for r in rows:
            key = str(r["key"] or "")
            default_name = key.split(":", 1)[1].strip().lower() if ":" in key else ""
            try:
                entries = json.loads(r["data"] or "[]")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                comm = str(item.get("commodity_name") or item.get("commodity") or default_name).strip().lower()
                if not comm:
                    continue
                for field in ("price_buy", "price_sell"):
                    raw_val = item.get(field)
                    try:
                        val = float(raw_val)
                    except (TypeError, ValueError):
                        continue
                    if val > 0:
                        buckets.setdefault(comm, []).append(val)
        return {comm: float(statistics.median(vals)) for comm, vals in buckets.items() if vals}

    def get_roast_quotes(self, user_query: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if user_query:
                like = f"%{user_query.strip()}%"
                rows = self._conn.execute(
                    "SELECT * FROM roast_quotes WHERE user_uid = ? OR user_name LIKE ? "
                    "ORDER BY COALESCE(score, 0) DESC, created_at DESC LIMIT ?",
                    (user_query.strip(), like, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM roast_quotes ORDER BY COALESCE(score, 0) DESC, created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_roast_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM roast_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_roast_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO roast_meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )
            self._conn.commit()

    def set_roast_optout(self, user_uid: str, opted_out: bool) -> None:
        with self._lock:
            if opted_out:
                self._conn.execute("INSERT OR IGNORE INTO roast_optout(user_uid) VALUES (?)", (user_uid,))
            else:
                self._conn.execute("DELETE FROM roast_optout WHERE user_uid = ?", (user_uid,))
            self._conn.commit()

    def is_roast_opted_out(self, user_uid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM roast_optout WHERE user_uid = ?", (user_uid,)).fetchone()
        return row is not None

    def mark_ingested_file(self, key: str, name: str, kind: str, result: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ingested_files(key, name, kind, result, ingested_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET result = excluded.result, ingested_at = excluded.ingested_at
                """,
                (key, name, kind, result, _now_ts()),
            )
            self._conn.commit()

    def is_file_ingested(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM ingested_files WHERE key = ?", (key,)).fetchone()
        return row is not None
