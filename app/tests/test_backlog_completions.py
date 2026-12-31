"""End-to-end tests covering all v2 backlog completions (excluding legacy v1 integrations)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from moneypenny.config import (
    EconomySettings,
    RadioSettings,
    RuntimePaths,
    Secrets,
    VoiceSettings,
)
from moneypenny.db.store import Database
from moneypenny.duplex_server import DuplexServer, DuplexServerConfig
from moneypenny.economy import EconomyService
from moneypenny.music import (
    LocalLibrary,
    SpotifyApiClient,
    TidalSessionManager,
    Track,
    resolve_spotify_collection,
    resolve_spotify_or_tidal,
)
from moneypenny.radio import RadioDirector
from moneypenny.rights import Identity, Role
from moneypenny.roast import RoastService, score_quote
from moneypenny.runtime import AppRuntime
from moneypenny.voice import DuplexVoiceEngine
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
    paths.doctrine_dir.mkdir(parents=True, exist_ok=True)
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="cid",
        spotify_client_secret="csec",
        mcp_token="tok",
        session_secret="sec",
    )
    return AppRuntime(paths, secrets)


def _admin() -> Identity:
    return Identity(source="ts_chat", uid="admin-1", name="Commander", client_id=10, web_role=Role.ADMIN)


def _member(uid: str = "mem-1", name: str = "Pilot") -> Identity:
    return Identity(source="ts_chat", uid=uid, name=name, client_id=11, web_role=Role.MEMBER)


def _voiced_pcm(samples: int = 1600, amp: int = 12000) -> bytes:
    return struct.pack(f"<{samples}h", *([amp if i % 2 == 0 else -amp for i in range(samples)]))


def _silent_pcm(samples: int = 1600) -> bytes:
    return b"\x00\x00" * samples


class _FakeIpc:
    def __init__(self) -> None:
        self.connected = True
        self.ts_connected = True
        self.ts_client_id = 1
        self.ts_channel_id = 5
        self.native_opus = True
        self.chats: list[tuple[str, str, int | None]] = []
        self.nicknames: list[str] = []
        self.whispers: list[dict[str, Any]] = []
        self.played: list[str] = []
        self.played_sources: list[tuple[str, str]] = []
        self.ducks: list[tuple[bool, float | None]] = []
        self.flushed = 0
        self.tx_pcm: list[bytes] = []
        self.tx_ended = 0
        self.rx_voice_rates: list[int] = []
        self.clients: list[dict[str, Any]] = [
            {"id": 1, "nickname": "Moneypenny", "channel_id": 5, "client_type": 0, "server_groups": []},
            {"id": 10, "nickname": "Commander", "channel_id": 5, "client_type": 0, "server_groups": ["6"]},
            {"id": 11, "nickname": "Pilot", "channel_id": 5, "client_type": 0, "server_groups": ["7"]},
        ]

    async def send_chat(self, body: str, *, target: str = "channel", target_id: int | None = None) -> bool:
        self.chats.append((target, body, target_id))
        return True

    async def send_cmd(self, _cmd: dict[str, Any]) -> bool:
        return True

    async def set_hud(self, **_kw: Any) -> bool:
        return True

    async def set_icecast(self, _url: str | None) -> bool:
        return True

    async def set_rx_voice_config(self, sample_rate: int) -> bool:
        self.rx_voice_rates.append(sample_rate)
        return True

    async def set_nickname(self, nickname: str) -> bool:
        self.nicknames.append(nickname)
        return True

    async def set_whisper_target(
        self,
        *,
        channels: list[int] | None = None,
        clients: list[int] | None = None,
        server_group_id: int | None = None,
        all_clients: bool = False,
    ) -> bool:
        self.whispers.append(
            {
                "channels": list(channels or []),
                "clients": list(clients or []),
                "server_group_id": server_group_id,
                "all_clients": all_clients,
            }
        )
        return True

    async def clear_whisper_target(self) -> bool:
        return await self.set_whisper_target()

    async def list_clients(self) -> list[dict[str, Any]]:
        return list(self.clients)

    async def list_channels(self) -> list[dict[str, Any]]:
        return [{"id": 5, "name": "Ops"}]

    async def set_volume(self, _v: float) -> bool:
        return True

    async def set_duck(self, active: bool, duck_volume: float | None = None) -> bool:
        self.ducks.append((active, duck_volume))
        return True

    async def play(self, track_id: str, source: str, **_kw: Any) -> bool:
        self.played.append(track_id)
        self.played_sources.append((track_id, source))
        return True

    async def stop_playback(self) -> bool:
        return True

    async def pause(self) -> bool:
        return True

    async def resume(self) -> bool:
        return True

    async def seek(self, _s: float) -> bool:
        return True

    async def flush_voice(self) -> bool:
        self.flushed += 1
        return True

    def next_utterance_id(self) -> int:
        return 1

    async def push_voice_pcm(self, _uid: int, pcm: bytes, **_kw: Any) -> bool:
        self.tx_pcm.append(pcm)
        return True

    async def end_voice_utterance(self, _uid: int) -> bool:
        self.tx_ended += 1
        return True

    async def get_status(self) -> dict[str, Any]:
        return {"playback": {"playing": False}}

    def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


@pytest.mark.asyncio
async def test_duplex_server_live_loopback_turn_tool_text_and_barge_in() -> None:
    tool_outputs: list[str] = []
    cancel_started = asyncio.Event()

    async def fake_stt(_audio: bytes) -> str:
        return "check status"

    async def fake_llm(_spk: int, text: str, _wav: bytes | None, call_tool: Any) -> str:
        assert "check status" in text
        out = await call_tool("status", "")
        tool_outputs.append(out)
        return "All green. Standing by."

    async def fake_tts(text: str) -> tuple[bytes, int]:
        if "slow" in text.lower():
            cancel_started.set()
            await asyncio.sleep(5.0)
        return b"\x01\x00" * 400, 16000

    cfg = DuplexServerConfig(
        host="127.0.0.1",
        port=0,
        silero_vad_path="/nonexistent/silero.onnx",
        piper_model_path="/nonexistent/piper.onnx",
        silence_ms=20,
        chunk_bytes=512,
    )
    server = DuplexServer(cfg, stt_fn=fake_stt, llm_fn=fake_llm, tts_fn=fake_tts)
    await server.start()
    try:
        async with httpx.AsyncClient() as client:
            health = await client.get(f"http://127.0.0.1:{server.bound_port}/health")
            assert health.status_code == 200
            assert health.json()["protocol"] == "moneypenny-duplex-v1"

        ipc = _FakeIpc()
        transcripts: list[str] = []

        async def on_tool(_spk: int, name: str, _args: str) -> str:
            return f"tool-ok:{name}"

        async def on_tr(_spk: int, text: str) -> None:
            transcripts.append(text)

        engine = DuplexVoiceEngine(
            VoiceSettings(mode="duplex", duplex_ws_url=f"ws://127.0.0.1:{server.bound_port}/v1/duplex"),
            ipc,  # type: ignore[arg-type]
            on_tool_call=on_tool,
            on_transcript=on_tr,
        )
        engine.set_channel_human_count(1)
        engine.start()
        try:
            for _ in range(50):
                if engine._ws is not None:
                    break
                await asyncio.sleep(0.02)
            assert engine._ws is not None

            # 1) Full audio turn -> STT -> tool_call -> tool_result -> TTS deltas -> response.done
            engine.note_transcript(10, "Moneypenny")
            await engine.push_rx_pcm(10, False, _voiced_pcm(4800, 12000))
            await asyncio.sleep(0.05)
            await engine.push_rx_pcm(10, False, _silent_pcm(1600))
            for _ in range(100):
                if ipc.tx_ended >= 1:
                    break
                await asyncio.sleep(0.02)
            assert "check status" in transcripts
            assert tool_outputs == ["tool-ok:status"]
            assert ipc.tx_pcm and ipc.tx_ended >= 1

            # 2) input_text path
            prev_ended = ipc.tx_ended
            assert await engine.speak("Ready.") is True
            for _ in range(100):
                if ipc.tx_ended > prev_ended:
                    break
                await asyncio.sleep(0.02)
            assert ipc.tx_ended > prev_ended

            # 3) Instant barge-in cancellation (<200ms)
            assert await engine.speak("This is a slow response.") is True
            await asyncio.wait_for(cancel_started.wait(), timeout=2.0)
            t0 = time.monotonic()
            await engine.interrupt()
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            assert elapsed_ms < 200.0
            assert ipc.flushed >= 1
        finally:
            await engine.close()
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_whisper_broadcast_op_broadcast_and_nickname_sync(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    fake_ipc = _FakeIpc()
    runtime.ipc = fake_ipc  # type: ignore[assignment]
    runtime.hud.ipc = fake_ipc  # type: ignore[assignment]
    adm = _admin()

    # Live nickname sync on hello and reload_settings
    await runtime._on_ipc_event({"event": "hello", "ts_connected": True})
    assert fake_ipc.nicknames == ["Moneypenny"]
    assert fake_ipc.rx_voice_rates == [16000]
    updated = runtime.settings.model_copy(deep=True)
    updated.bot_nickname = "Col. Penny"
    runtime.reload_settings(updated)
    await asyncio.sleep(0.02)
    assert fake_ipc.nicknames[-1] == "Col. Penny"

    # !whisper modes
    assert (await runtime.router.dispatch_text("!whisper channel 4 9", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.whispers[-1]["channels"] == [4, 9]
    assert (await runtime.router.dispatch_text("!whisper client Commander", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.whispers[-1]["clients"] == [10]
    assert (await runtime.router.dispatch_text("!whisper group 6", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.whispers[-1]["server_group_id"] == 6
    assert (await runtime.router.dispatch_text("!whisper all", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.whispers[-1]["all_clients"] is True
    assert (await runtime.router.dispatch_text("!whisper clear", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.whispers[-1] == {"channels": [], "clients": [], "server_group_id": None, "all_clients": False}

    # !broadcast and !op broadcast
    assert (await runtime.router.dispatch_text("!broadcast All hands on deck", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.chats[-1] == ("server", "All hands on deck", None)
    await runtime.router.dispatch_text("!op start Test Op", adm)
    assert (await runtime.router.dispatch_text("!op broadcast Form up", adm)).ok is True  # type: ignore[union-attr]
    assert fake_ipc.chats[-1] == ("server", "[OP BROADCAST] Form up", None)
    runtime.db.close()


@pytest.mark.asyncio
async def test_doctrine_valid_from_and_valid_until_fts_and_vec_cache(tmp_path: Path) -> None:
    db = Database(tmp_path / "doc.db")
    db.replace_doctrine_doc(
        source="future.md",
        title="Future",
        classification="unclassified",
        tags="",
        valid_from="2030-01-01",
        valid_until=None,
        content_sha256="a",
        total_bytes=10,
        chunks=[{"heading": "H", "content": "orbital docking protocol alpha", "embedding": [1.0, 0.0, 0.0]}],
    )
    db.replace_doctrine_doc(
        source="expired.md",
        title="Expired",
        classification="unclassified",
        tags="",
        valid_from="2020-01-01",
        valid_until="2021-01-01",
        content_sha256="b",
        total_bytes=10,
        chunks=[{"heading": "H", "content": "orbital docking protocol beta", "embedding": [1.0, 0.0, 0.0]}],
    )
    db.replace_doctrine_doc(
        source="current.md",
        title="Current",
        classification="unclassified",
        tags="",
        valid_from="2024-01-01",
        valid_until="2028-12-31",
        content_sha256="c",
        total_bytes=10,
        chunks=[{"heading": "H", "content": "orbital docking protocol gamma", "embedding": [1.0, 0.0, 0.0]}],
    )

    hits = db.search_doctrine_hybrid(
        "orbital docking protocol",
        allowed_classifications={"unclassified"},
        query_embedding=[1.0, 0.0, 0.0],
        ref_date="2026-06-01",
    )
    assert [h.payload["source"] for h in hits] == ["current.md"]
    db.close()


@pytest.mark.asyncio
async def test_economy_patch_diff_and_trade_routes_offline_fallback(tmp_path: Path) -> None:
    db = Database(tmp_path / "econ.db")
    db.insert_terminal_snapshot(
        source="ocr",
        terminal_name="Outpost Buy",
        prices=[{"commodity": "Laranite", "price_buy": 20.0, "price_sell": None}],
    )
    db.insert_terminal_snapshot(
        source="ocr",
        terminal_name="TDD Sell",
        prices=[{"commodity": "Laranite", "price_buy": None, "price_sell": 35.0}],
    )
    secrets = Secrets("", "", "", "", "", "", "", "", "", "sec")
    svc = EconomyService(
        db,
        EconomySettings(uex_base_url="http://127.0.0.1:9", sc_trade_base_url="http://127.0.0.1:9"),
        secrets,
    )
    try:
        routes = await svc.lookup_trade_routes("laranite")
        assert routes["source"] == "local_snapshots"
        assert routes["routes"][0]["profit_per_scu"] == 15.0

        # Seed baselines first (no noise KG facts emitted)
        r1 = await svc.run_patch_diff(patch_label="4.1")
        assert r1["seeded"] >= 38
        assert r1["kg_facts_added"] == 0

        # Shift Quantanium baseline by -20% so current price is >= +10% higher
        db.upsert_patch_baseline("commodity", "quantanium", "4.0", {"name": "Quantanium", "price": 15000.0})
        db.add_kg_fact("PatchDiff:Quantanium", "[4.0] Old baseline fact", valid_from="2025-01-01")

        r2 = await svc.run_patch_diff(patch_label="4.2")
        assert r2["kg_facts_added"] >= 1
        active_kg = db.search_kg_facts("Quantanium", include_expired=False, ref_date="2099-01-01")
        assert any("4.2" in f["fact"] for f in active_kg)
        all_kg = db.search_kg_facts("Quantanium", include_expired=True)
        assert any(f["valid_until"] for f in all_kg if "4.0" in f["fact"])
    finally:
        await svc.close()
        db.close()


@pytest.mark.asyncio
async def test_queue_parity_commands_tags_yt_saved_and_roast(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    fake_ipc = _FakeIpc()
    runtime.ipc = fake_ipc  # type: ignore[assignment]
    runtime.music.ipc = fake_ipc  # type: ignore[assignment]
    runtime.hud.ipc = fake_ipc  # type: ignore[assignment]
    for name in ("alpha.mp3", "beta.mp3", "gamma.mp3", "jingle.mp3"):
        (runtime.paths.music_dir / name).write_bytes(b"fake")
    runtime.library.scan()

    # Override album/artist metadata in memory for !album / !artist tests
    for t in runtime.library.tracks:
        t.artist = "SynthCorp" if t.title != "gamma" else "AmbientLab"
        t.album = "OpsMix" if t.title in ("alpha", "beta") else "Other"
        t.genre = "Synthwave"
        t.bpm = 120
        t.musical_key = "8A"

    # Embedded tag seeding never overwrites operator tags
    runtime.db.upsert_track_tags("local:alpha.mp3", genre="CustomGenre", bumper=False)
    runtime.library.sync_tags_to_db(runtime.db)
    assert runtime.db.get_track_tags("local:alpha.mp3")["genre"] == "CustomGenre"  # type: ignore[index]
    assert runtime.db.get_track_tags("local:beta.mp3")["genre"] == "Synthwave"  # type: ignore[index]

    adm = _admin()
    # !play, !add, !playnext, !jump, !prev, !remove, !clear, !mode
    await runtime.router.dispatch_text("!play alpha", adm)
    await runtime.router.dispatch_text("!add beta", adm)
    await runtime.router.dispatch_text("!playnext gamma", adm)
    assert [t.title for t in runtime.music.queue] == ["gamma", "beta"]

    await runtime.router.dispatch_text("!jump 1", adm)
    assert runtime.music.current is not None and runtime.music.current.title == "gamma"
    await runtime.router.dispatch_text("!prev", adm)
    assert runtime.music.current is not None and runtime.music.current.title == "alpha"

    await runtime.router.dispatch_text("!remove 1", adm)
    await runtime.router.dispatch_text("!clear", adm)
    assert len(runtime.music.queue) == 0

    assert (await runtime.router.dispatch_text("!mode loop", adm)).ok is True  # type: ignore[union-attr]
    await runtime.music.handle_track_ended(runtime.music.current.track_key)
    assert runtime.music.current.title == "alpha"
    assert (await runtime.router.dispatch_text("!mode rloop", adm)).ok is True  # type: ignore[union-attr]
    assert (await runtime.router.dispatch_text("!mode seq", adm)).ok is True  # type: ignore[union-attr]

    # !album / !artist
    assert "2 track(s)" in (await runtime.router.dispatch_text("!album OpsMix", adm)).reply  # type: ignore[union-attr]
    await runtime.router.dispatch_text("!clear", adm)
    assert "3 track(s)" in (await runtime.router.dispatch_text("!artist SynthCorp", adm)).reply  # type: ignore[union-attr]

    # !rate / !unrate
    await runtime.router.dispatch_text("!rate 5", _member("m1", "P1"))
    assert "Removed" in (await runtime.router.dispatch_text("!unrate", _member("m1", "P1"))).reply  # type: ignore[union-attr]

    # !vote (2 humans in channel -> 2 votes needed)
    r_v1 = await runtime.router.dispatch_text("!vote", _member("m1", "P1"))
    assert "1/2" in r_v1.reply  # type: ignore[union-attr]
    r_v2 = await runtime.router.dispatch_text("!vote", _member("m2", "P2"))
    assert "passed" in r_v2.reply.lower()  # type: ignore[union-attr]

    # !karaoke / !test / !tags / !unban
    assert "ON" in (await runtime.router.dispatch_text("!karaoke", adm)).reply  # type: ignore[union-attr]
    assert fake_ipc.ducks[-1][0] is True
    assert "Voice test" in (await runtime.router.dispatch_text("!test", adm)).reply  # type: ignore[union-attr]
    assert (await runtime.router.dispatch_text("!tags set local:jingle.mp3 bumper=1 mood=hype", adm)).ok is True  # type: ignore[union-attr]
    assert runtime.db.get_track_tags("local:jingle.mp3")["bumper"] == 1  # type: ignore[index]

    runtime.db.blacklist_add("local:gamma.mp3", name="Gamma Track", reason="nope")
    assert (await runtime.router.dispatch_text("!unban Gamma Track", adm)).ok is True  # type: ignore[union-attr]
    assert runtime.db.is_blacklisted("local:gamma.mp3") is False

    # yt_saved local cache hit
    yt_dir = runtime.paths.music_dir / "yt_saved"
    yt_dir.mkdir(exist_ok=True)
    saved_opus = yt_dir / "dQw4w9WgXcQ.opus"
    saved_opus.write_bytes(b"opus")
    runtime.db.upsert_yt_saved("dQw4w9WgXcQ", str(saved_opus), "Cached Song", "Artist", 120)
    cached_t = runtime.music._apply_yt_saved_cache(
        Track("youtube:dQw4w9WgXcQ", "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "Cached Song")
    )
    assert cached_t is not None and cached_t.platform == "local" and cached_t.source == str(saved_opus.resolve())

    # Roast scoring + roast_meta + !roastin
    hi_score, _ = score_quote("Oops I forgot the shields and exploded everything!")
    lo_score, _ = score_quote("hello there friend")
    assert hi_score > lo_score
    roast_svc = RoastService(runtime.db, runtime.settings.roast, runtime.llm)
    runtime.llm.settings.enabled = False
    roast_svc.maybe_capture("u1", "Ace", "hello there friend")
    roast_svc.maybe_capture("u1", "Ace", "Oops I forgot the shields and exploded everything!")
    quotes = runtime.db.get_roast_quotes("Ace", limit=5)
    assert "Oops" in quotes[0]["text"]
    await roast_svc.roast_target("Ace")
    st_r = await runtime.router.dispatch_text("!roast status", _member("m1", "P1"))
    assert "1 delivered" in st_r.reply and "Ace" in st_r.reply  # type: ignore[union-attr]
    runtime.db.set_roast_optout("m1", True)
    assert (await runtime.router.dispatch_text("!roastin", _member("m1", "P1"))).ok is True  # type: ignore[union-attr]
    assert runtime.db.is_roast_opted_out("m1") is False

    # Audio jingle bumper fires before upcoming radio track
    radio = RadioDirector(
        runtime.db,
        runtime.library,
        runtime.music,
        RadioSettings(enabled=True, bumper_every_n_tracks=1),
    )
    runtime.music.current = None
    runtime.music.queue.clear()
    await radio.on_player_idle()
    assert runtime.music.current is not None and runtime.music.current.track_key == "local:jingle.mp3"
    assert len(runtime.music.queue) == 1

    # Radio cold-start on boot + alone-stop presence gate
    runtime.settings.radio.enabled = True
    runtime.settings.radio.empty_channel_stop_sec = 0
    runtime.radio.enabled = True
    fake_ipc.clients = [c for c in fake_ipc.clients if int(c["id"]) == 1]
    await runtime._maybe_radio_presence_gate()
    assert runtime.music.paused is True and runtime._radio_paused_alone is True
    fake_ipc.clients.append({"id": 10, "nickname": "Commander", "channel_id": 5, "client_type": 0})
    await runtime._maybe_radio_presence_gate()
    assert runtime.music.paused is False and runtime._radio_paused_alone is False

    runtime.db.close()


@pytest.mark.asyncio
async def test_spotify_oauth_track_and_collection_mock(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com" and request.url.path == "/api/token":
            return httpx.Response(200, json={"access_token": "tok123", "expires_in": 3600})
        if "/v1/tracks/" in str(request.url):
            return httpx.Response(200, json={"name": "Starlight", "artists": [{"name": "SynthOne"}]})
        if "/v1/albums/" in str(request.url):
            return httpx.Response(
                200,
                json={"items": [{"name": "TrackA", "artists": [{"name": "BandA"}]}]},
            )
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def _make_client(**kw: Any) -> httpx.AsyncClient:
        return real_async_client(transport=httpx.MockTransport(handler), **kw)

    yt_mock = AsyncMock(
        side_effect=lambda q, requested_by="": Track(
            f"youtube:{q[:6]}",
            "youtube",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            q,
            requested_by=requested_by,
        )
    )
    with (
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_client),
        patch("moneypenny.music.resolve_youtube", yt_mock),
        patch("moneypenny.music._SPOTIFY_CLIENT", SpotifyApiClient()),
    ):
        tr = await resolve_spotify_or_tidal(
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
            spotify_client_id="cid",
            spotify_client_secret="csec",
        )
        assert tr is not None and "Starlight" in tr.title

        col = await resolve_spotify_collection(
            "https://open.spotify.com/album/4uLU6hMCjMI75M1A2tKUQC",
            spotify_client_id="cid",
            spotify_client_secret="csec",
        )
        assert len(col) == 1 and "TrackA" in col[0].title

    # Silence unused tmp_path check
    assert isinstance(LocalLibrary(tmp_path), LocalLibrary)


@pytest.mark.asyncio
async def test_tidal_hifi_oauth_jit_collections_search_and_fallthrough(tmp_path: Path) -> None:
    import sys

    runtime = _make_runtime(tmp_path)
    fake_ipc = _FakeIpc()
    runtime.ipc = fake_ipc  # type: ignore[assignment]
    runtime.music.ipc = fake_ipc  # type: ignore[assignment]
    runtime.hud.ipc = fake_ipc  # type: ignore[assignment]
    runtime.settings.rights.dj_server_groups = ["dj-grp"]
    runtime.rights.settings = runtime.settings.rights

    class _FakeQuality:
        low_96k = "LOW"
        low_320k = "HIGH"
        high_lossless = "LOSSLESS"
        hi_res_lossless = "HI_RES_LOSSLESS"

    class _FakeConfig:
        def __init__(self, quality: str = "LOSSLESS") -> None:
            self.quality = quality

    class _FakeTrackObj:
        def __init__(self, tid: int, name: str, artist: str, album: str, sess: Any) -> None:
            self.id = tid
            self.name = name
            self.artist = SimpleNamespace(name=artist)
            self.artists = [SimpleNamespace(name=artist)]
            self.album = SimpleNamespace(name=album)
            self.duration = 215.0
            self._sess = sess

        def get_url(self) -> str:
            if self.id == 222222:
                raise RuntimeError("PKCE/manifest required")
            if self._sess.config.quality == "HI_RES_LOSSLESS":
                raise RuntimeError("DASH only")
            return f"https://sp-ad-fa.audio.tidal.com/flac/{self.id}-{self._sess.config.quality}.flac"

        def get_stream(self) -> Any:
            q = self._sess.config.quality

            class _Manifest:
                def __init__(self) -> None:
                    self.is_encrypted = False

                def get_urls(self) -> list[str]:
                    if q == "HI_RES_LOSSLESS":
                        return [
                            "https://sp-ad-fa.audio.tidal.com/init.mp4",
                            "https://sp-ad-fa.audio.tidal.com/seg1.mp4",
                        ]
                    return [f"https://sp-ad-fa.audio.tidal.com/bts/{q}.flac"]

            return SimpleNamespace(get_stream_manifest=lambda: _Manifest())

    created_sessions: list[Any] = []

    class _FakeSession:
        def __init__(self, config: Any | None = None) -> None:
            self.config = config or _FakeConfig()
            self.token_type = "Bearer"
            self.session_id = "sess-1"
            self.access_token = ""
            self.refresh_token = ""
            self.is_pkce = False
            self.expiry_time = None
            self.country_code = "US"
            created_sessions.append(self)

        def login_oauth(self) -> tuple[Any, concurrent.futures.Future[Any]]:
            fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
            info = SimpleNamespace(
                verification_uri="link.tidal.com",
                verification_uri_complete="link.tidal.com/ABCDE",
                user_code="ABCDE",
                expires_in=300,
                device_code="SECRET-DEVICE-CODE",
            )
            self._pending_fut = fut
            return info, fut

        def check_login(self) -> bool:
            return bool(self.access_token)

        def load_oauth_session(
            self,
            token_type: str,
            access_token: str,
            refresh_token: str | None = None,
            expiry_time: Any = None,
            is_pkce: bool = False,
        ) -> bool:
            self.token_type = token_type
            self.access_token = access_token
            self.refresh_token = refresh_token or ""
            self.expiry_time = expiry_time
            self.is_pkce = is_pkce
            return bool(access_token)

        def track(self, tid: int) -> Any:
            if tid == 999999:
                raise RuntimeError("not found")
            return _FakeTrackObj(tid, f"HiFi Track {tid}", "Lossless Artist", "Studio Album", self)

        def album(self, _aid: str) -> Any:
            return SimpleNamespace(
                tracks=lambda limit=25: [
                    _FakeTrackObj(101, "Alb One", "Artist A", "Record", self),
                    _FakeTrackObj(102, "Alb Two", "Artist A", "Record", self),
                ][:limit]
            )

        def playlist(self, _pid: str) -> Any:
            return SimpleNamespace(
                tracks=lambda limit=25: [
                    _FakeTrackObj(201, "PL One", "Artist P", "Comp", self),
                    _FakeTrackObj(202, "PL Two", "Artist P", "Comp", self),
                ][:limit]
            )

        def mix(self, _mid: str) -> Any:
            return SimpleNamespace(
                items=lambda: [_FakeTrackObj(301, "Mix One", "Artist M", "Mix", self)]
            )

        def search(self, query: str, models: Any = None, limit: int = 5) -> dict[str, Any]:
            assert models is not None
            self.refresh_token = "rotated-refresh-tok"
            return {
                "tracks": [
                    _FakeTrackObj(555, f"Result {query}", "Tidal Band", "HiFi LP", self),
                ][:limit]
            }

    fake_tidalapi = SimpleNamespace(
        Quality=_FakeQuality,
        Config=_FakeConfig,
        Session=_FakeSession,
        media=SimpleNamespace(Track=_FakeTrackObj),
    )

    adm = _admin()
    dj = Identity(
        source="ts_chat",
        uid="dj-1",
        name="DJUser",
        client_id=12,
        server_groups=("dj-grp",),
        web_role=Role.GUEST,
    )

    def oembed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oembed.tidal.com":
            return httpx.Response(200, json={"title": "Fallback Song", "author_name": "Fallback Artist"})
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def _make_client(**kw: Any) -> httpx.AsyncClient:
        return real_async_client(transport=httpx.MockTransport(oembed_handler), **kw)

    yt_mock = AsyncMock(
        side_effect=lambda q, requested_by="": Track(
            "youtube:fb1234",
            "youtube",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            q,
            requested_by=requested_by,
        )
    )

    with (
        patch.dict(sys.modules, {"tidalapi": fake_tidalapi}),
        patch("moneypenny.music.is_safe_public_url_async", AsyncMock(return_value=True)),
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_client),
        patch("moneypenny.music.resolve_youtube", yt_mock),
    ):
        # 1. Rights & BrainDisposer guardrails on !tidal login/logout
        r_deny = await runtime.router.dispatch_text("!tidal login", dj)
        assert r_deny is not None and not r_deny.ok
        r_llm_deny = await runtime.disposer.dispose_tool_call("tidal", "login", adm)
        assert not r_llm_deny.ok

        # 2. Non-blocking device-code login (zero secret leakage) + 0600 persistence
        r_login = await runtime.router.dispatch_text("!tidal login", adm)
        assert r_login is not None and r_login.ok
        assert "https://link.tidal.com/ABCDE" in r_login.reply
        assert "ABCDE" in r_login.reply
        assert "SECRET-DEVICE-CODE" not in r_login.reply
        sess = created_sessions[-1]
        sess.access_token = "tok-initial"
        sess.refresh_token = "ref-initial"
        sess._pending_fut.set_result(True)
        session_file = runtime.paths.data_dir / ".tidal-session.json"
        assert session_file.is_file()
        if os.name == "posix":
            assert (session_file.stat().st_mode & 0o777) == 0o600

        # 3. Reload from disk in fresh TidalSessionManager + persist rotated refresh token
        reloaded_mgr = TidalSessionManager(session_file)
        hits = await reloaded_mgr.search_tracks("synthwave", limit=3)
        assert len(hits) == 1 and hits[0].track_key == "tidal:555"
        assert hits[0].platform == "tidal"
        saved_json = json.loads(session_file.read_text(encoding="utf-8"))
        assert saved_json["refresh_token"]["data"] == "rotated-refresh-tok"

        # 4. Canonical track URL + JIT stream URL resolution + BTS fallback + HI_RES MPD step-down
        r_play = await runtime.router.dispatch_text("!play https://tidal.com/browse/track/987654", adm)
        assert r_play is not None and r_play.ok
        assert runtime.music.current is not None
        assert runtime.music.current.track_key == "tidal:987654"
        assert runtime.music.current.platform == "tidal"
        assert runtime.music.current.source == "https://tidal.com/browse/track/987654"
        assert fake_ipc.played_sources[-1] == (
            "tidal:987654",
            "https://sp-ad-fa.audio.tidal.com/flac/987654-LOSSLESS.flac",
        )

        # HI_RES_LOSSLESS multi-segment MPD steps down to single-file LOSSLESS FLAC via get_stream()
        runtime.settings.music.tidal_quality = "HI_RES_LOSSLESS"
        r_hires = await runtime.router.dispatch_text("!play https://tidal.com/browse/track/222222", adm)
        assert r_hires is not None and r_hires.ok
        assert fake_ipc.played_sources[-1] == (
            "tidal:222222",
            "https://sp-ad-fa.audio.tidal.com/bts/LOSSLESS.flac",
        )
        runtime.settings.music.tidal_quality = "LOSSLESS"

        # 5. Album, playlist, and mix expansion
        r_alb = await runtime.router.dispatch_text("!play https://tidal.com/browse/album/4242", adm)
        assert r_alb is not None and r_alb.ok and "Alb One" in r_alb.reply
        assert any(t.track_key == "tidal:102" for t in runtime.music.queue)

        r_pl = await runtime.router.dispatch_text(
            "!playlist add ops https://tidal.com/browse/playlist/abc-123", adm
        )
        assert r_pl is not None and r_pl.ok and "2 track(s)" in r_pl.reply
        mix_tracks = await runtime._resolve_single_or_collection("tidal:mix:mix-77", adm)
        assert [t.track_key for t in mix_tracks] == ["tidal:301"]

        # 6. !tidal search, !tidal <query>, and !play tidal:<query>
        r_search = await runtime.router.dispatch_text("!tidal search midnight", adm)
        assert r_search is not None and r_search.ok and "tidal:555" in r_search.reply
        r_direct = await runtime.router.dispatch_text("!tidal midnight", adm)
        assert r_direct is not None and r_direct.ok and runtime.music.current.track_key == "tidal:555"
        r_pref = await runtime.router.dispatch_text("!play tidal:midnight", adm)
        assert r_pref is not None and r_pref.ok and runtime.music.current.track_key == "tidal:555"

        # 7. Console Tidal search & admin login routes
        runtime.db.create_user("boss", "StrongPass123!", role="admin")
        app = create_app(runtime, manage_lifecycle=False)
        client = TestClient(app)
        client.post("/login", data={"username": "boss", "password": "StrongPass123!"}, follow_redirects=False)
        lib_html = client.get("/library").text
        import re as _re

        csrf_match = _re.search(r'name="csrf_token"\s+value="([^"]+)"', lib_html)
        assert csrf_match is not None
        csrf = csrf_match.group(1)
        r_web_search = client.post(
            "/actions/library/tidal-search", data={"query": "synth", "csrf_token": csrf}
        )
        assert r_web_search.status_code == 200 and "tidal:555" in r_web_search.text
        r_web_login = client.post("/actions/tidal/login", data={"csrf_token": csrf})
        assert r_web_login.status_code == 200 and "link.tidal.com/ABCDE" in r_web_login.text
        assert "SECRET-DEVICE-CODE" not in r_web_login.text

        # 8. Unauthenticated oEmbed fallback & HTML-to-ffmpeg fallthrough regression
        assert (await runtime.router.dispatch_text("!tidal logout", adm)).ok is True  # type: ignore[union-attr]
        assert not session_file.exists()
        fb_track = await runtime.music.resolve_query("https://tidal.com/browse/track/987654")
        assert fb_track is not None and fb_track.platform == "youtube" and "Fallback" in fb_track.title

        # Unresolved Tidal & Spotify URLs must NEVER fall through to raw HTTP stream: playback
        assert await runtime.music.resolve_query("https://tidal.com/browse/album/999") is None
        assert await runtime.music.resolve_query("https://open.spotify.com/album/1234567890abc") is None

    runtime.db.close()


@pytest.mark.asyncio
async def test_empty_teamspeak_stops_music_ignores_afk_and_resumes_in_joined_channel(tmp_path: Path) -> None:
    from moneypenny.config import AppSettings

    # 1. Defaults match v1 auto-follow + 10s empty-channel auto-pause
    defaults = AppSettings()
    assert defaults.auto_follow is True
    assert defaults.radio.empty_channel_stop_sec == 10

    # 2. Legacy SQLite settings row missing empty_channel_stop_sec upgrades once, then preserves overrides
    legacy_db = Database(tmp_path / "legacy.db")
    try:
        legacy_payload = json.dumps({"bot_nickname": "LegacyBot", "auto_follow": False, "radio": {"enabled": True}})
        with legacy_db._lock:
            legacy_db._conn.execute(
                "INSERT INTO settings(key, version, data_json, updated_at) VALUES (?, ?, ?, ?)",
                ("app_settings", 1, legacy_payload, 1),
            )
            legacy_db._conn.commit()
        upgraded = legacy_db.get_settings()
        assert upgraded.auto_follow is True
        assert upgraded.radio.empty_channel_stop_sec == 10
        assert upgraded.bot_nickname == "LegacyBot"
        # Explicit operator opt-out after upgrade is preserved verbatim
        upgraded.auto_follow = False
        upgraded.radio.empty_channel_stop_sec = -1
        legacy_db.save_settings(upgraded)
        reloaded = legacy_db.get_settings()
        assert reloaded.auto_follow is False
        assert reloaded.radio.empty_channel_stop_sec == -1
    finally:
        legacy_db.close()

    # 3. End-to-end manual playback pause when alone, AFK ignore, and single-event move+resume
    class _PresenceIpc(_FakeIpc):
        def __init__(self) -> None:
            super().__init__()
            self.ts_client_id = 1
            self.ts_channel_id = 20
            self.channels: list[dict[str, Any]] = [
                {"id": 10, "name": "AFK / Away"},
                {"id": 20, "name": "Ops"},
                {"id": 30, "name": "Bridge"},
            ]
            self.clients = [
                {"id": 1, "nickname": "Moneypenny", "channel_id": 20, "client_type": 0, "server_groups": []},
                {"id": 10, "nickname": "Commander", "channel_id": 20, "client_type": 0, "server_groups": ["6"]},
            ]
            self.joined: list[int | None] = []
            self.paused_calls = 0
            self.resumed_calls = 0

        async def list_channels(self) -> list[dict[str, Any]]:
            return list(self.channels)

        async def join_channel_rpc(
            self, *, channel_id: int | None = None, channel_name: str | None = None
        ) -> tuple[bool, str]:
            _ = channel_name
            self.joined.append(channel_id)
            if channel_id and channel_id > 0:
                self.ts_channel_id = int(channel_id)
                for c in self.clients:
                    if int(c["id"]) == self.ts_client_id:
                        c["channel_id"] = int(channel_id)
            return True, "ok"

        async def pause(self) -> bool:
            self.paused_calls += 1
            return True

        async def resume(self) -> bool:
            self.resumed_calls += 1
            return True

    runtime = _make_runtime(tmp_path / "rt")
    try:
        (runtime.paths.music_dir / "ops_theme.mp3").write_bytes(b"fake")
        runtime.library.scan()
        fake_ipc = _PresenceIpc()
        runtime.ipc = fake_ipc  # type: ignore[assignment]
        runtime.music.ipc = fake_ipc  # type: ignore[assignment]
        runtime.hud.ipc = fake_ipc  # type: ignore[assignment]
        runtime.settings.idle_channel = "AFK / Away"
        runtime.settings.auto_follow = True
        runtime.settings.radio.empty_channel_stop_sec = 0
        runtime.settings.radio.enabled = False
        runtime.radio.enabled = False

        adm = _admin()
        r_play = await runtime.router.dispatch_text("!play ops_theme", adm)
        assert r_play is not None and r_play.ok is True
        assert runtime.music.current is not None and runtime.music.paused is False

        # Last listener moves to AFK / Away -> bot parks in AFK and pauses playback
        fake_ipc.clients[1]["channel_id"] = 10
        await runtime._on_ipc_event({"event": "ts_client_moved", "client_id": 10, "target_channel_id": 10})
        assert fake_ipc.ts_channel_id == 10
        assert runtime.music.paused is True
        assert runtime._radio_paused_alone is True

        # Another listener enters AFK / Away -> music stays paused (AFK never triggers resume)
        fake_ipc.clients.append(
            {"id": 11, "nickname": "Sleepy", "channel_id": 10, "client_type": 0, "server_groups": ["7"]}
        )
        await runtime._on_ipc_event({"event": "ts_client_enter", "client_id": 11, "nickname": "Sleepy"})
        assert fake_ipc.ts_channel_id == 10
        assert runtime.music.paused is True
        assert runtime._radio_paused_alone is True

        # Listener joins non-AFK Bridge (#30) -> single event moves bot AND immediately resumes playback
        fake_ipc.clients.append(
            {"id": 12, "nickname": "Pilot", "channel_id": 30, "client_type": 0, "server_groups": ["7"]}
        )
        await runtime._on_ipc_event({"event": "ts_client_enter", "client_id": 12, "nickname": "Pilot"})
        assert fake_ipc.ts_channel_id == 30
        assert runtime.music.paused is False
        assert runtime._radio_paused_alone is False
        assert fake_ipc.resumed_calls >= 1

        # 4. Empty-server Radio cold-start holds playback until a non-AFK user joins
        runtime._library_ready = True
        runtime.music.current = None
        runtime.music.paused = False
        runtime.music.queue.clear()
        runtime.settings.radio.enabled = True
        runtime.radio.enabled = True
        runtime._user_stopped_radio = False
        runtime._radio_paused_alone = False
        fake_ipc.clients = [
            {"id": 1, "nickname": "Moneypenny", "channel_id": 10, "client_type": 0, "server_groups": []}
        ]
        fake_ipc.ts_channel_id = 10
        await runtime._fill_radio_when_ready()
        assert runtime.music.current is None
        assert runtime._radio_paused_alone is True

        fake_ipc.clients.append(
            {"id": 15, "nickname": "WingLead", "channel_id": 30, "client_type": 0, "server_groups": ["6"]}
        )
        await runtime._on_ipc_event({"event": "ts_client_enter", "client_id": 15, "nickname": "WingLead"})
        assert fake_ipc.ts_channel_id == 30
        assert runtime.music.current is not None
        assert runtime._radio_paused_alone is False
    finally:
        await runtime.tidal.close()
        await runtime.llm.close()
        runtime.db.close()
