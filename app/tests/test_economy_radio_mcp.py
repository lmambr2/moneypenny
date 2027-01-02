"""Tests for Star Citizen Economy, Hangar parser, Radio harmonic wheel, and MCP server."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from moneypenny.config import AppSettings, RadioSettings, RightsSettings, Secrets
from moneypenny.control import CommandResult, CommandRouter
from moneypenny.db.store import Database
from moneypenny.economy import (
    ORE_CATALOG,
    REFINERY_METHODS,
    calculate_refinery,
    clean_ship_name,
    sync_ship_list_to_db,
)
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.mcp_server import build_mcp_router
from moneypenny.music import LocalLibrary, MusicController, is_safe_public_url_async
from moneypenny.radio import RadioDirector, harmonic_compatibility, to_camelot
from moneypenny.rights import RightsEvaluator


def test_economy_catalog_and_refinery_math() -> None:
    assert len(ORE_CATALOG) == 38
    assert len(REFINERY_METHODS) == 6
    res = calculate_refinery("quantanium", 32, "dinyx")
    assert res["ore"] == "Quantanium"
    assert res["yield_pct"] == 95
    assert res["refined_scu"] == 30.4
    assert res["net_profit_auec"] > res["raw_sale_auec"]


def test_ship_list_converging_strip_and_sync(tmp_path: Path) -> None:
    name, qty, notes = clean_ship_name("- 2x Drake Corsair `#combat` *Org Flagship* (LTI)")
    assert name == "Drake Corsair"
    assert qty == 2
    assert notes is not None and "Org Flagship" in notes and "LTI" in notes

    md = """# Org Fleet
## ColonelAllie
- 1x Drake Corsair *Flagship* `#multi`
- 2x MISC Prospector
## Vance
- Aegis Eclipse
"""
    db = Database(tmp_path / "fleet.db")
    stats = sync_ship_list_to_db(db, md)
    assert stats == {"owners": 2, "ships": 3}
    fleet = db.list_fleet("Corsair")
    assert len(fleet) == 1 and fleet[0]["owner_name"] == "ColonelAllie"
    db.close()


def test_radio_camelot_wheel_and_blacklist(tmp_path: Path) -> None:
    assert to_camelot("A", "minor") == (8, "A")
    assert to_camelot("C", "major") == (8, "B")
    assert harmonic_compatibility((8, "A"), (9, "A")) == 1.0
    assert harmonic_compatibility((8, "A"), (8, "B")) == 0.9
    assert harmonic_compatibility((8, "A"), (2, "A")) == 0.0

    music_dir = tmp_path / "music"
    music_dir.mkdir()
    (music_dir / "track1.mp3").write_bytes(b"fake")
    (music_dir / "track2.mp3").write_bytes(b"fake")

    db = Database(tmp_path / "radio.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    lib = LocalLibrary(music_dir)
    lib.scan()
    db.blacklist_add("local:track1.mp3", reason="nope")
    mc = MusicController(db, ipc, lib)
    radio = RadioDirector(db, lib, mc, RadioSettings(enabled=True))
    picked = radio.pick_next_track()
    assert picked is not None
    assert picked.track_key == "local:track2.mp3"
    db.close()


def test_tag_phrase_search_requires_every_token_and_excludes_bumpers(tmp_path: Path) -> None:
    db = Database(tmp_path / "tags.db")
    db.upsert_track_tags("rock1", genre="Rock")
    db.upsert_track_tags("hard", genre="Hard Rock")
    db.upsert_track_tags("classical", genre="Classical")
    db.upsert_track_tags("xmas", genre="Christmas")
    db.upsert_track_tags("classic-xmas", genre="Christmas", subgenre="Classic")
    db.upsert_track_tags("jingle", genre="Hard Rock", bumper=1)

    hard_rock = db.search_track_keys_by_tags("hard rock")
    assert hard_rock == ["hard"]

    classic_xmas = db.search_track_keys_by_tags("classic christmas")
    assert classic_xmas == ["classic-xmas"]
    assert "classical" not in classic_xmas
    assert "xmas" not in classic_xmas

    assert sorted(db.search_track_keys_by_tags("christmas")) == ["classic-xmas", "xmas"]
    assert db.search_track_keys_by_tags("lo-fi beats") == []
    db.close()


def test_mcp_bearer_auth_and_high_impact_confirmation(tmp_path: Path) -> None:
    settings = AppSettings(active_profiles=["star_citizen", "valheim"])
    settings.mcp.enabled = True
    secrets = Secrets.from_env(tmp_path)
    # Construct Secrets with known MCP token
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="super-secret-mcp-token",
        session_secret=secrets.session_secret,
    )
    router = CommandRouter(RightsEvaluator(RightsSettings()))

    async def fake_status(_c, _i):
        return CommandResult(True, "all green")

    async def fake_stop(_c, _i):
        return CommandResult(True, "stopped")

    async def fake_kick(_c, _i):
        return CommandResult(True, "kicked target")

    router.register("status", fake_status)
    router.register("stop", fake_stop)
    router.register("kick", fake_kick)

    app = FastAPI()
    app.include_router(build_mcp_router(lambda: settings, secrets, router))
    client = TestClient(app)

    # Missing token -> 401
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401

    hdrs = {"Authorization": "Bearer super-secret-mcp-token"}
    r_ping = client.post("/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 99, "method": "ping"})
    assert r_ping.status_code == 200 and r_ping.json()["result"] == {}
    r_notif = client.post(
        "/mcp",
        headers=hdrs,
        json={"jsonrpc": "2.0", "id": None, "method": "notifications/initialized"},
    )
    assert r_notif.status_code == 200 and r_notif.json()["result"] == {}

    r_list = client.post("/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r_list.status_code == 200
    tools = r_list.json()["result"]["tools"]
    assert len(tools) == 37
    tool_names = {t["name"] for t in tools}
    assert "tidal" in tool_names
    assert {
        "refine",
        "crew",
        "op",
        "playlist",
        "forget",
        "kick",
        "stop",
        "valheim-mods",
        "skills",
        "tags",
        "whisper",
        "broadcast",
        "patchdiff",
    }.issubset(tool_names)
    from moneypenny.mcp_server import HIGH_IMPACT_TOOLS

    assert {"kick", "moveall", "blacklist"} == HIGH_IMPACT_TOOLS

    # Transport `stop` MUST execute immediately in one call without confirmation (S4 fix)
    r_stop = client.post(
        "/mcp",
        headers=hdrs,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "stop", "arguments": {}}},
    )
    assert r_stop.json()["result"]["isError"] is False
    assert r_stop.json()["result"]["content"][0]["text"] == "stopped"

    # Destructive moderation (`kick`) without confirmed=true -> NEEDS_CONFIRMATION
    r_unconf = client.post(
        "/mcp",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kick", "arguments": {"nickname": "Rowdy"}},
        },
    )
    assert r_unconf.json()["result"]["isError"] is True
    assert "NEEDS_CONFIRMATION" in r_unconf.json()["result"]["content"][0]["text"]

    # With confirmed=true -> executes
    r_conf = client.post(
        "/mcp",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kick", "arguments": {"nickname": "Rowdy", "confirmed": True}},
        },
    )
    assert r_conf.json()["result"]["isError"] is False
    assert r_conf.json()["result"]["content"][0]["text"] == "kicked target"


@pytest.mark.asyncio
async def test_python_async_ssrf_guard_blocks_private_and_local_urls() -> None:
    for bad in (
        "http://127.0.0.1:11434/api",
        "http://169.254.169.254/latest",
        "http://0.0.0.0/",
        "http://[::ffff:127.0.0.1]/x",
        "http://user@example.com/a.mp3",
        "file:///etc/passwd",
    ):
        assert await is_safe_public_url_async(bad) is False
