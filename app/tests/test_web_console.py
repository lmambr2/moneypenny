"""Tests for Zero-Node Operator Console (auth, CSRF, secret masking, zero CDN, English-only)."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from moneypenny.config import RuntimePaths, Secrets
from moneypenny.runtime import AppRuntime
from moneypenny.web.app import create_app


def _make_runtime(tmp_path: Path) -> AppRuntime:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    secrets = Secrets(
        ts_server_password="SUPER_SECRET_TS_PASSWORD",
        ts_webquery_api_key="SUPER_SECRET_WEBQUERY_KEY",
        ts_identity="",
        llm_api_key="SUPER_SECRET_LLM_KEY",
        uex_api_key="",
        tidal_token="SUPER_SECRET_TIDAL_TOKEN",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="SUPER_SECRET_MCP_TOKEN",
        session_secret="test-session-secret",
        stt_api_key="SUPER_SECRET_STT_KEY",
    )
    return AppRuntime(paths, secrets)


def test_operator_console_auth_csrf_secret_masking_and_zero_cdn(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    # Health works unauthenticated
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    # First visit redirects to /setup when no users exist
    r0 = client.get("/", follow_redirects=False)
    assert r0.status_code == 307
    assert r0.headers["location"] == "/setup"

    # Complete first-run setup
    r_setup = client.post(
        "/setup",
        data={"username": "admin", "password": "StrongPassword123!", "ts_nickname": "AdminTS"},
        follow_redirects=False,
    )
    assert r_setup.status_code == 303

    # Second /setup must fail closed
    r_setup2 = client.post(
        "/setup",
        data={"username": "attacker", "password": "StrongPassword123!"},
        follow_redirects=False,
    )
    assert r_setup2.status_code == 403

    # Render console, verify zero external CDN references, extract CSRF token
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "/static/vendor/htmx.min.js" in r_home.text
    assert "/static/vendor/alpine.min.js" in r_home.text
    assert "cdn.jsdelivr.net" not in r_home.text
    assert "unpkg.com" not in r_home.text

    m = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', r_home.text)
    assert m is not None
    csrf = m.group(1)

    # POST without CSRF token MUST fail 403
    r_no_csrf = client.post("/actions/command", data={"command": "!status"})
    assert r_no_csrf.status_code == 403

    # POST with valid CSRF executes through CommandRouter
    r_cmd = client.post(
        "/actions/command",
        headers={"X-CSRF-Token": csrf},
        data={"command": "!refine quantanium 10 dinyx"},
    )
    assert r_cmd.status_code == 200
    assert "Quantanium" in r_cmd.text

    # Settings & Diagnostics pages NEVER leak secret values
    for page in ("/settings", "/diagnostics", "/library", "/radio", "/doctrine", "/economy"):
        resp = client.get(page)
        assert resp.status_code == 200, f"{page} returned {resp.status_code}"
        for leaked in (
            "SUPER_SECRET_TS_PASSWORD",
            "SUPER_SECRET_WEBQUERY_KEY",
            "SUPER_SECRET_LLM_KEY",
            "SUPER_SECRET_MCP_TOKEN",
            "SUPER_SECRET_STT_KEY",
            "SUPER_SECRET_TIDAL_TOKEN",
        ):
            assert leaked not in resp.text

    # Verify radio filters can be set and then HONESTLY cleared on save (PR #108 regression guard)
    r_set = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "radio_mood_filter": "calm",
            "radio_bpm_max": "110",
            "radio_bumper_topics": "ops",
        },
    )
    assert r_set.status_code == 200
    assert runtime.settings.radio.mood_filter == ["calm"]
    assert runtime.settings.radio.bpm_max == 110.0
    assert runtime.settings.radio.bumper_topics == ["ops"]

    r_clear = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "radio_mood_filter": "",
            "radio_bpm_max": "",
            "radio_bumper_topics": "",
        },
    )
    assert r_clear.status_code == 200
    assert runtime.settings.radio.mood_filter == []
    assert runtime.settings.radio.bpm_max is None
    assert runtime.settings.radio.bumper_topics == []

    # Create a low-privilege member user and confirm rank gating on web actions
    runtime.db.create_user("pilot", "PilotPassword123!", role="member")
    member_client = TestClient(app)
    r_login = member_client.post(
        "/login",
        data={"username": "pilot", "password": "PilotPassword123!"},
        follow_redirects=False,
    )
    assert r_login.status_code == 303
    m_home = member_client.get("/")
    m_csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', m_home.text).group(1)  # type: ignore[union-attr]

    # Member cannot save settings or execute !kick, !doctrine reindex, or !playlist play
    r_forbid_settings = member_client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": m_csrf},
        data={"bot_nickname": "Hacked"},
    )
    assert r_forbid_settings.status_code == 403
    assert member_client.post("/actions/tidal/logout", headers={"X-CSRF-Token": m_csrf}).status_code == 403
    for cmd in ("!kick Boss", "!doctrine reindex", "!playlist play ops"):
        r_forbid = member_client.post(
            "/actions/command",
            headers={"X-CSRF-Token": m_csrf},
            data={"command": cmd},
        )
        assert "Denied" in r_forbid.text

    # Radio state toggled via !radio on persists in SQLite & survives unrelated settings saves
    r_radio_on = client.post(
        "/actions/command",
        headers={"X-CSRF-Token": csrf},
        data={"command": "!radio on"},
    )
    assert r_radio_on.status_code == 200
    assert runtime.radio.enabled is True
    assert runtime.db.get_settings().radio.enabled is True

    r_other_save = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={"bot_nickname": "Col. Penny"},
    )
    assert r_other_save.status_code == 200
    assert runtime.radio.enabled is True
    assert runtime.db.get_settings().radio.enabled is True

    # Saving rights sgid fields & voice_mode updates RightsSettings and hot-reloads VoiceEngine
    r_rights_voice = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "rights_admin_server_groups": "6, 106",
            "rights_dj_server_groups": "7, 103",
            "voice_mode": "duplex",
        },
    )
    assert r_rights_voice.status_code == 200
    assert runtime.settings.rights.admin_server_groups == ["6", "106"]
    assert runtime.settings.rights.dj_server_groups == ["7", "103"]
    assert runtime.voice.diagnostics()["mode"] == "duplex"
    assert runtime.voice.diagnostics()["engine"] == "duplex"

    # Saving & clearing per-command rank/group overrides hot-reloads SQLite and RightsEvaluator
    r_ovr = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={"rights_command_overrides": "kick = analyst | 8, 9\nckick = dj | 10"},
    )
    assert r_ovr.status_code == 200
    assert "kick" in runtime.settings.rights.command_overrides
    assert runtime.settings.rights.command_overrides["kick"].min_role == "analyst"
    assert runtime.settings.rights.command_overrides["kick"].allowed_server_groups == ["8", "9"]
    assert runtime.settings.rights.command_overrides["channelkick"].min_role == "dj"
    assert runtime.db.get_settings().rights.command_overrides["kick"].allowed_server_groups == ["8", "9"]

    r_ovr_clear = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={"rights_command_overrides": ""},
    )
    assert r_ovr_clear.status_code == 200
    assert runtime.settings.rights.command_overrides == {}

    # Saving & clearing Tidal bridge settings and admin-only logout
    r_tidal = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "music_tidal_bridge_url": "http://127.0.0.1:8081",
            "music_tidal_quality": "HIGH",
        },
    )
    assert r_tidal.status_code == 200
    assert runtime.settings.music.tidal_bridge_url == "http://127.0.0.1:8081"
    assert runtime.settings.music.tidal_quality == "HIGH"
    r_tidal_clear = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={"music_tidal_bridge_url": "", "music_tidal_quality": "LOSSLESS"},
    )
    assert r_tidal_clear.status_code == 200
    assert runtime.settings.music.tidal_bridge_url == ""
    assert runtime.settings.music.tidal_quality == "LOSSLESS"
    assert client.post("/actions/tidal/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    runtime.db.close()


def test_english_only_source_policy() -> None:
    """Enforce English-only source policy across media/src and app/src (including \\uXXXX escapes)."""
    repo_root = Path(__file__).resolve().parents[2]
    cjk_re = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f]")
    esc_re = re.compile(r"\\u([0-9a-fA-F]{4})|\\u\{([0-9a-fA-F]{4,6})\}")
    scanned = 0
    for base in (repo_root / "media" / "src", repo_root / "app" / "src"):
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or "vendor" in p.parts:
                continue
            if p.suffix not in (".rs", ".py", ".html", ".css", ".sql"):
                continue
            scanned += 1
            text = p.read_text(encoding="utf-8", errors="ignore")
            decoded = esc_re.sub(
                lambda m: chr(int(m.group(1) or m.group(2), 16)),
                text,
            )
            assert not cjk_re.search(decoded), f"Non-English CJK characters found in {p}"
    assert scanned > 20
