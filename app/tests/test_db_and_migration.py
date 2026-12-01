"""Tests for v2 SQLite store, Argon2id/bcrypt upgrade, and idempotent v1->v2 migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import bcrypt

from moneypenny.db.migrate_v1 import migrate_v1_to_v2
from moneypenny.db.store import Database


def _create_realistic_v1_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT UNIQUE, passwordHash TEXT,
            createdAt INTEGER, updatedAt INTEGER, role TEXT
        );
        CREATE TABLE play_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, botId TEXT, songId TEXT,
            songName TEXT, artist TEXT, album TEXT, platform TEXT, coverUrl TEXT, playedAt TEXT
        );
        CREATE TABLE track_ratings (
            track_key TEXT, rater TEXT, stars INTEGER, updated_at INTEGER,
            PRIMARY KEY (track_key, rater)
        );
        CREATE TABLE user_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_uid TEXT, fact TEXT, created_at INTEGER
        );
        CREATE TABLE kg_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT, fact TEXT,
            valid_from TEXT, valid_until TEXT, diary TEXT, created_by_uid TEXT, created_at INTEGER
        );
        CREATE TABLE hangar_profiles (
            owner_key TEXT PRIMARY KEY, uid TEXT, callsign TEXT, display_name TEXT, updated_at INTEGER
        );
        CREATE TABLE user_ships (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_key TEXT, ship_id TEXT,
            ship_name TEXT, qty INTEGER, notes TEXT, catalog_matched INTEGER, updated_at INTEGER
        );
        CREATE TABLE work_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_name TEXT, qty INTEGER,
            lines_json TEXT, created_by TEXT, created_at INTEGER
        );
        CREATE TABLE roast_quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_uid TEXT, user_name TEXT,
            text TEXT, created_at INTEGER, score INTEGER, reason TEXT
        );
        CREATE TABLE roast_optout (user_uid TEXT PRIMARY KEY);
        """
    )
    legacy_hash = bcrypt.hashpw(b"LegacyPass!23", bcrypt.gensalt(rounds=4)).decode("utf-8")
    conn.execute(
        "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)",
        ("u-1", "allie", legacy_hash, 1700000000, 1700000000, "admin"),
    )
    conn.execute(
        "INSERT INTO play_history(botId, songId, songName, artist, album, platform, coverUrl, playedAt) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("default", "local:a.mp3", "Hyperdrive", "SynthCorp", "EP", "local", "", "2026-01-01 00:00:00"),
    )
    conn.execute("INSERT INTO track_ratings VALUES (?, ?, ?, ?)", ("local:a.mp3", "uid1", 5, 1700000000))
    conn.execute(
        "INSERT INTO user_memory(user_uid, fact, created_at) VALUES (?, ?, ?)",
        ("uid1", "Prefers Drake Corsair", 1700000000),
    )
    conn.execute(
        "INSERT INTO kg_facts(subject, fact, created_at) VALUES (?, ?, ?)",
        ("Stanton", "Refinery bonus at ARC-L1", 1700000000),
    )
    conn.execute(
        "INSERT INTO hangar_profiles VALUES (?, ?, ?, ?, ?)",
        ("allie", "uid1", "Allie", "Allie", 1700000000),
    )
    conn.execute(
        "INSERT INTO user_ships(owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("allie", "corsair", "Drake Corsair", 1, "Flagship", 1, 1700000000),
    )
    conn.execute(
        "INSERT INTO work_orders(item_name, qty, lines_json, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
        ("P4-AR", 10, '[{"item":"P4-AR","qty":10}]', "allie", 1700000000),
    )
    conn.execute(
        "INSERT INTO roast_quotes(user_uid, user_name, text, created_at) VALUES (?, ?, ?, ?)",
        ("uid2", "Bob", "I definitely won't crash into the hangar doors again", 1700000000),
    )
    conn.commit()
    conn.close()


def test_v1_migration_is_idempotent_strips_secrets_and_upgrades_bcrypt(tmp_path: Path) -> None:
    v1_db = tmp_path / "v1.db"
    v2_db = tmp_path / "v2.db"
    v1_cfg = tmp_path / "config.json"
    _create_realistic_v1_db(v1_db)
    v1_cfg.write_text(
        json.dumps(
            {
                "botNickname": "Col. Moneypenny",
                "defaultVolume": 42,
                "llmUrl": "http://127.0.0.1:11434",
                "llmModel": "gemma-4-12b",
                "llmApiKey": "sk-secret-must-not-enter-db",
                "ts6ApiKey": "ts6-secret-key",
                "uexApiKey": "uex-secret-key",
                "radioEnabled": True,
            }
        ),
        encoding="utf-8",
    )

    rep1 = migrate_v1_to_v2(v1_db_path=v1_db, v2_db_path=v2_db, v1_config_path=v1_cfg)
    assert rep1.counts["users"] == 1
    assert rep1.counts["play_history"] == 1
    assert rep1.counts["user_ships"] == 1
    assert rep1.counts["work_orders"] == 1
    assert rep1.settings_migrated is True
    assert set(rep1.secrets_to_move_to_env) == {"LLM_API_KEY", "TS6_API_KEY", "UEX_API_KEY"}

    # Second run must be completely idempotent (zero duplicate rows).
    rep2 = migrate_v1_to_v2(v1_db_path=v1_db, v2_db_path=v2_db, v1_config_path=v1_cfg)
    assert rep2.counts["users"] == 0
    assert rep2.counts["play_history"] == 0
    assert rep2.counts["user_memory"] == 0

    db = Database(v2_db)
    try:
        settings = db.get_settings()
        assert settings.bot_nickname == "Col. Moneypenny"
        assert settings.default_volume == 42.0
        assert settings.llm.primary_url == "http://127.0.0.1:11434/v1"
        assert settings.radio.enabled is True
        # Ensure zero secret strings exist anywhere inside the settings JSON
        raw_settings = settings.model_dump_json()
        assert "sk-secret-must-not-enter-db" not in raw_settings
        assert "ts6-secret-key" not in raw_settings

        # Legacy bcrypt login works AND transparently upgrades hash to Argon2id!
        user = db.authenticate_user("allie", "LegacyPass!23")
        assert user is not None and user["role"] == "admin"
        row = db._conn.execute("SELECT password_hash FROM users WHERE username='allie'").fetchone()
        assert str(row["password_hash"]).startswith("$argon2id$")
        # Upgraded Argon2id password still verifies cleanly
        assert db.authenticate_user("allie", "LegacyPass!23") is not None
        assert db.authenticate_user("allie", "WrongPass") is None
    finally:
        db.close()
