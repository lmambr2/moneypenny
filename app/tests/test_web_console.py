"""Tests for Zero-Node Operator Console (auth, CSRF, secret masking, zero CDN, English-only)."""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from moneypenny.config import AppSettings, RuntimePaths, Secrets, npu_hub_url_allowed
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


def test_npu_hub_url_allowed_rejects_public_and_link_local():
    assert npu_hub_url_allowed("http://169.254.169.254/") is False
    assert npu_hub_url_allowed("http://1.1.1.1/") is False
    assert npu_hub_url_allowed("https://example.com/") is False
    assert npu_hub_url_allowed("http://[fe80::1]/") is False


def test_npu_hub_url_allowed_accepts_loopback_and_private():
    assert npu_hub_url_allowed("http://127.0.0.1:18095") is True
    assert npu_hub_url_allowed("http://192.168.1.250:18095") is True
    assert npu_hub_url_allowed("http://10.1.2.3:18095") is True
    assert npu_hub_url_allowed("http://100.64.0.1:18095") is True
    assert npu_hub_url_allowed("http://localhost:18095") is True


def test_app_settings_rejects_public_npu_hub_url():
    with pytest.raises(ValidationError):
        AppSettings(npu_hub_url="http://169.254.169.254/")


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

    # Settings & Diagnostics pages NEVER leak secret values (even without optional `tidalapi` extra)
    import sys

    import pytest

    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "tidalapi", None)
        diag_no_tidal = client.get("/diagnostics")
        assert diag_no_tidal.status_code == 200
        assert "SUPER_SECRET_TIDAL_TOKEN" not in diag_no_tidal.text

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

    # Music radio director toggle + vision minimum confidence round-trip
    r_music = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "music_radio_enabled": "on",
            "vision_min_confidence": "0.4",
        },
    )
    assert r_music.status_code == 200
    assert runtime.settings.music_radio_enabled is True
    assert runtime.settings.vision_min_confidence == 0.4

    # Non-loopback/non-private NPU hub URL is rejected without leaking exception details
    r_bad_npu = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "npu_hub_url": "http://169.254.169.254/",
        },
    )
    assert r_bad_npu.status_code == 400
    assert "Settings validation failed." in r_bad_npu.text
    assert "169.254.169.254" not in r_bad_npu.text
    assert "ValidationError" not in r_bad_npu.text
    assert "Traceback" not in r_bad_npu.text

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
    assert runtime.voice.diagnostics()["mode"] == "cascaded"
    assert runtime.voice.diagnostics()["engine"] == "cascaded"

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

    # New pages render without leaking secrets or referencing external CDNs
    for page in ("/history", "/harness"):
        resp = client.get(page)
        assert resp.status_code == 200, f"{page} returned {resp.status_code}"
        assert "cdn.jsdelivr.net" not in resp.text
        assert "SUPER_SECRET_LLM_KEY" not in resp.text

    # AI Harness dry-run mode records proposed tool calls without mutating live queue/volume
    from unittest.mock import AsyncMock

    async def _fake_chat(_prompt, *, disposer=None, caller=None, **_kw):
        assert disposer is not None and caller is not None
        res = await disposer.dispose_tool_call("vol", "12", caller)
        return f"Done: {res.reply}"

    runtime.llm.chat = AsyncMock(side_effect=_fake_chat)  # type: ignore[method-assign]
    prev_vol = runtime.music.volume
    r_dry = client.post(
        "/actions/harness/run",
        headers={"X-CSRF-Token": csrf},
        data={"prompt": "set vol 12", "_dry_run_present": "1", "dry_run": "on"},
    )
    assert r_dry.status_code == 200
    assert "DRY-RUN" in r_dry.text
    assert "Would execute" in r_dry.text
    assert runtime.music.volume == prev_vol

    # Live mode executes through CommandRouter
    r_live = client.post(
        "/actions/harness/run",
        headers={"X-CSRF-Token": csrf},
        data={"prompt": "set vol 12", "_dry_run_present": "1"},
    )
    assert r_live.status_code == 200
    assert "LIVE TOOLS" in r_live.text
    assert runtime.music.volume == 12.0

    # Track tag editor saves and shows up in SQLite
    r_tag = client.post(
        "/actions/library/tags",
        headers={"X-CSRF-Token": csrf},
        data={"track_key": "local:demo.mp3", "genre": "Synthwave", "bpm": "118", "musical_key": "8A", "bumper": "on"},
    )
    assert r_tag.status_code == 200
    saved_tags = runtime.db.get_track_tags("local:demo.mp3")
    assert saved_tags is not None and saved_tags["bpm"] == 118 and saved_tags["bumper"] == 1

    # Blacklist unblock removes entry
    runtime.db.blacklist_add("local:bad.mp3", name="Bad Song", reason="test")
    r_unblock = client.post(
        "/actions/blacklist/remove",
        headers={"X-CSRF-Token": csrf},
        data={"track_key": "local:bad.mp3"},
        follow_redirects=False,
    )
    assert r_unblock.status_code == 303
    assert runtime.db.is_blacklisted("local:bad.mp3") is False

    # Radio profile switch applies preset filters
    r_prof = client.post(
        "/actions/radio/profile",
        headers={"X-CSRF-Token": csrf},
        data={"profile": "mining"},
        follow_redirects=False,
    )
    assert r_prof.status_code == 303
    assert runtime.settings.radio.active_profile == "mining"

    # Work order done & clear
    wo1 = runtime.db.create_work_order("Quantanium", 10, [])
    runtime.db.create_work_order("Gold", 5, [])
    r_done = client.post(
        f"/actions/economy/workorder/{wo1}/done",
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert r_done.status_code == 303
    assert len(runtime.db.list_work_orders()) == 1
    r_clr = client.post("/actions/economy/workorders/clear", headers={"X-CSRF-Token": csrf}, follow_redirects=False)
    assert r_clr.status_code == 303
    assert runtime.db.list_work_orders() == []

    # Admin password reset upgrades credential and invalidates old login
    pilot_user = next(u for u in runtime.db.list_users() if u["username"] == "pilot")
    r_reset = client.post(
        f"/actions/users/{pilot_user['id']}/reset-password",
        headers={"X-CSRF-Token": csrf},
        data={"new_password": "NewStrongPassword99!"},
        follow_redirects=False,
    )
    assert r_reset.status_code == 303
    assert runtime.db.authenticate_user("pilot", "PilotPassword123!") is None
    assert runtime.db.authenticate_user("pilot", "NewStrongPassword99!") is not None

    # Full AppSettings advanced fields roundtrip
    r_adv = client.post(
        "/actions/settings/save",
        headers={"X-CSRF-Token": csrf},
        data={
            "llm_fallback_url": "http://127.0.0.1:11435/v1",
            "llm_temperature": "0.65",
            "rag_top_k": "9",
            "voice_wake_words": "penny, colonel",
            "voice_vad_threshold": "0.6",
            "voice_silence_ms": "800",
            "radio_empty_channel_stop_sec": "120",
            "radio_youtube_seed_ratio": "0.25",
            "radio_youtube_seed_queries": "space synthwave, ambient sci-fi",
            "economy_patch_diff_interval_hours": "12",
            "rights_command_overrides": "patchdiff = dj",
            "music_save_youtube_to_library": "on",
            "roast_capture_quotes": "false",
            "mcp_require_confirmation_for_high_impact": "true",
        },
    )
    assert r_adv.status_code == 200
    reloaded = runtime.db.get_settings()
    assert reloaded.llm.fallback_url == "http://127.0.0.1:11435/v1"
    assert reloaded.llm.temperature == 0.65
    assert reloaded.rag.top_k == 9
    assert reloaded.voice.wake_words == ["penny", "colonel"]
    assert reloaded.voice.vad_threshold == 0.6
    assert reloaded.voice.silence_ms == 800
    assert reloaded.radio.empty_channel_stop_sec == 120
    assert reloaded.radio.youtube_seed_ratio == 0.25
    assert reloaded.radio.youtube_seed_queries == ["space synthwave", "ambient sci-fi"]
    assert reloaded.economy.patch_diff_interval_hours == 12.0
    assert reloaded.rights.command_overrides["patchdiff"].min_role == "dj"
    assert reloaded.music.save_youtube_to_library is True
    assert reloaded.roast.capture_quotes is False
    assert reloaded.mcp.require_confirmation_for_high_impact is True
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


@pytest.mark.asyncio
async def test_login_password_check_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow password check must leave the console event loop free to run other work."""
    runtime = _make_runtime(tmp_path)
    runtime.db.create_user("admin", "StrongPassword123!", role="admin")
    app = create_app(runtime, manage_lifecycle=False)
    real_auth = runtime.db.authenticate_user
    started = threading.Event()
    release = threading.Event()

    def blocking_auth(username: str, password: str):
        started.set()
        if not release.wait(timeout=0.5):
            return None
        return real_auth(username, password)

    monkeypatch.setattr(runtime.db, "authenticate_user", blocking_auth)

    async def watcher() -> None:
        for _ in range(80):
            if started.is_set():
                release.set()
                return
            await asyncio.sleep(0.01)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        watch = asyncio.create_task(watcher())
        response = await client.post(
            "/login",
            data={"username": "admin", "password": "StrongPassword123!"},
            follow_redirects=False,
        )
        await watch
    assert response.status_code == 303
    runtime.db.close()
