"""Comprehensive tests for Moneypenny v2 Track A (Hardening), Track B (Completions/O1-O4), and Track C (E1-E5)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from moneypenny.brain import LlmClient
from moneypenny.config import (
    AppSettings,
    HudSettings,
    LlmSettings,
    MusicSettings,
    RoastSettings,
    RuntimePaths,
    Secrets,
    VoiceSettings,
)
from moneypenny.control import BrainDisposer, CommandResult, CommandRouter
from moneypenny.db.hybrid import Float16VectorCache, pack_vector
from moneypenny.db.store import Database
from moneypenny.economy import plan_wing_composition, sync_ship_list_to_db
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import is_safe_public_url_async, match_blocked_genre
from moneypenny.ops import TsHudSynchronizer, pick_autofollow_target
from moneypenny.rag import wait_for_fs_change
from moneypenny.rights import Identity, RightsEvaluator, RightsSettings, Role
from moneypenny.runtime import AppRuntime
from moneypenny.voice import (
    CascadedVoiceEngine,
    DuplexVoiceEngine,
    SpeakerFrameMixer,
    SpeechDetector,
    pop_complete_sentences,
    voice_command_shape_ok,
)
from moneypenny.web.app import create_app


def _make_runtime(tmp_path: Path) -> AppRuntime:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=tmp_path / "ts_drop",
        media_socket=tmp_path / "media.sock",
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    paths.doctrine_dir.mkdir(parents=True, exist_ok=True)
    paths.exports_dir.mkdir(parents=True, exist_ok=True)
    assert paths.ts_files_dir is not None
    paths.ts_files_dir.mkdir(parents=True, exist_ok=True)
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="test-mcp-token",
        session_secret="test-session-secret",
    )
    return AppRuntime(paths, secrets)


# ── Track A: Defaults, Sabotage Purge, VAD 512-Sample Buffer, Genre & SSRF ──


def test_uncapped_defaults_and_roast_pruning(tmp_path: Path) -> None:
    llm_cfg = LlmSettings()
    assert llm_cfg.max_tokens == 4096
    assert llm_cfg.analyst_max_tokens == 16384
    assert llm_cfg.num_ctx == 65536
    assert llm_cfg.embedding_model == "BAAI/bge-large-en-v1.5"

    voice_cfg = VoiceSettings()
    assert voice_cfg.max_utterance_sec == 45.0
    assert voice_cfg.user_aliases == {}

    roast_cfg = RoastSettings()
    assert "pg-13" not in roast_cfg.style_prompt.lower()

    music_cfg = MusicSettings()
    assert {"rap", "hip hop", "r&b", "trap", "drill", "reggaeton"}.issubset(set(music_cfg.blocked_genres))

    # S3: per-user quote pruning in SQLite
    db = Database(tmp_path / "roast.db")
    for idx in range(15):
        db.add_roast_quote("u1", "Pilot", f"Quote #{idx} long enough", max_per_user=10)
    quotes = db.get_roast_quotes("Pilot", limit=50)
    assert len(quotes) == 10
    db.close()


def test_silero_vad_accumulates_320_sample_frames_to_512() -> None:
    """B3 regression guard: 20 ms (320-sample) RX frames MUST reach Silero ONNX (512 samples)."""
    calls: list[int] = []

    class FakeInput:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeSileroSession:
        def get_inputs(self) -> list[FakeInput]:
            return [FakeInput("input"), FakeInput("state"), FakeInput("sr")]

        def run(self, _out: Any, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
            # 64 samples of Silero context, then the 512-sample window of new audio.
            assert feed["input"].shape == (1, 576)
            assert np.all(feed["input"][0, :64] == 0)
            calls.append(int(feed["input"].shape[1]))
            return [np.array([[0.85]], dtype=np.float32), np.zeros((2, 1, 128), dtype=np.float32)]

    det = SpeechDetector("", threshold=0.5)
    det._session = FakeSileroSession()

    # Frame 1: 320 samples (< 512) -> buffered, no ONNX call yet
    frame_20ms = struct.pack("<320h", *([2000] * 320))
    det.is_speech(speaker_id=7, pcm_16k=frame_20ms)
    assert len(calls) == 0

    # Frame 2: 320 + 320 = 640 >= 512 -> one ONNX window (64 context + 512 new) and 128 remainder.
    assert det.is_speech(speaker_id=7, pcm_16k=frame_20ms) is True
    assert calls == [576]


def test_word_boundary_blocked_genres_and_user_voice_aliases() -> None:
    blocked = ["rap", "hip hop", "r&b", "trap", "drill", "reggaeton"]
    assert match_blocked_genre("Latin Trap", blocked) == "trap"
    assert match_blocked_genre("Alternative R&B", blocked) == "r&b"
    assert match_blocked_genre("Gangsta Rap", blocked) == "rap"
    # Word boundaries MUST NOT false-positive on Soundtrack / Trapeze / Scrap
    assert match_blocked_genre("Original Soundtrack Ambient", blocked) is None
    assert match_blocked_genre("Trapeze Classic Rock", blocked) is None

    # S8: operator-defined voice.user_aliases work without hardcoded English alias tables
    ok_macro, cmd_macro = voice_command_shape_ok("red alert", {"red alert": "!op start Red Alert"})
    assert ok_macro is True and cmd_macro == "!op start Red Alert"


@pytest.mark.asyncio
async def test_async_ssrf_lan_stream_parity() -> None:
    # Loopback and cloud metadata are ALWAYS rejected even when allow_lan=True
    assert await is_safe_public_url_async("http://127.0.0.1:8000/live.ogg", allow_lan=True) is False
    assert await is_safe_public_url_async("http://169.254.169.254/latest/meta-data", allow_lan=True) is False

    # RFC1918 LAN Icecast stream blocked by default, permitted when allow_lan=True or host allowlisted
    assert await is_safe_public_url_async("http://192.168.1.50:8000/ops.ogg", allow_lan=False) is False
    assert await is_safe_public_url_async("http://192.168.1.50:8000/ops.ogg", allow_lan=True) is True
    assert (
        await is_safe_public_url_async(
            "http://192.168.1.50:8000/ops.ogg", allow_lan=False, allowed_hosts=["192.168.1.50"]
        )
        is True
    )


# ── Track B & O1-O4: Float16 Cache, Temporal Validity, Streaming TTS, Tool Loop ──


def test_float16_vector_cache_and_temporal_validity_plus_forget(tmp_path: Path) -> None:
    cache = Float16VectorCache()
    v1 = [1.0, 0.0, 0.0, 0.0]
    v2 = [0.0, 1.0, 0.0, 0.0]
    b1, d1 = pack_vector(v1)
    b2, d2 = pack_vector(v2)
    cache.build([(10, b1, d1, "org"), (20, b2, d2, "classified")])
    ranked = cache.top_k(v1, top_k=2, predicate=lambda cls: cls == "org")
    assert ranked == [(10, pytest.approx(1.0, abs=1e-3))]

    db = Database(tmp_path / "temporal.db")
    # Insert active vs. expired KG facts
    db.add_kg_fact("PyroGate", "Jump tunnel stable", valid_until="2099-01-01", embedding=v1)
    db.add_kg_fact("PyroGate", "Old jump code 1234", valid_until="2020-01-01", embedding=v1)
    hits = db.search_kg_facts("PyroGate", query_embedding=v1)
    assert len(hits) == 1
    assert "stable" in hits[0]["fact"]

    # !forget user memory & KG facts
    mid = db.add_user_memory("u42", "Prefers Anvil Arrow", embedding=v2)
    assert len(db.search_user_memory("u42", "Arrow")) == 1
    assert db.delete_user_memory("u42", str(mid)) == 1
    assert db.search_user_memory("u42", "Arrow") == []
    assert db.delete_kg_fact("PyroGate") >= 1
    db.close()


@pytest.mark.asyncio
async def test_streaming_sentence_splitter_and_piper_stream(tmp_path: Path) -> None:
    sents, rem = pop_complete_sentences("Colonel reporting in. Fleet is green! Stand by")
    assert sents == ["Colonel reporting in.", "Fleet is green!"]
    assert rem == "Stand by"

    ipc = MediaIpcClient(tmp_path / "unused.sock")
    spoken_sentences: list[str] = []
    pushed_frames: list[bytes] = []

    async def fake_utterance(_spk: int, _txt: str) -> str | None:
        return None

    engine = CascadedVoiceEngine(VoiceSettings(), ipc, fake_utterance)
    engine.tts._voice = object()  # mark resident Piper loaded

    def fake_synth(sentence: str) -> tuple[bytes, int]:
        spoken_sentences.append(sentence)
        return b"\x01\x00" * 200, 22050

    async def fake_push(_uid: int, pcm: bytes, sample_rate: int = 22050, channels: int = 1) -> bool:
        assert sample_rate == 22050 and channels == 1
        pushed_frames.append(pcm)
        return True

    async def fake_end(_uid: int) -> bool:
        return True

    engine.tts.synthesize_pcm = fake_synth  # type: ignore[method-assign]
    ipc.push_voice_pcm = fake_push  # type: ignore[method-assign]
    ipc.end_voice_utterance = fake_end  # type: ignore[method-assign]

    async def token_gen() -> AsyncIterator[str]:
        for tok in ["Alpha ", "wing ", "ready. ", "Proceed ", "to ", "Pyro!"]:
            yield tok

    full = await engine.speak_stream(token_gen())
    assert full == "Alpha wing ready. Proceed to Pyro!"
    assert spoken_sentences == ["Alpha wing ready.", "Proceed to Pyro!"]
    assert len(pushed_frames) == 2
    await engine.close()


def test_context_prompt_quotes_cleared_doctrine_without_a_second_gate() -> None:
    cfg = LlmSettings(backend="ollama", primary_url="http://mock.local/v1")
    secrets = Secrets("", "", "", "", "", "", "", "", "", "s")
    llm = LlmClient(cfg, secrets)
    messages = llm._build_messages(
        "what is fleet doctrine",
        session_key="s1",
        context_blocks=["[Doctrine: 4.8 Ship Weapons.md (restricted) — Kraken]\nBody."],
        analyst=False,
    )
    system = messages[0]["content"]
    assert "already limited to the caller's clearance" in system
    assert "Do not tell them to use `!ask` or `!analyst`" in system
    assert "4.8 Ship Weapons.md" in system


@pytest.mark.asyncio
async def test_llm_openai_tool_calling_loop_executes_brain_disposer() -> None:
    router = CommandRouter(RightsEvaluator(RightsSettings()))
    executed: list[str] = []

    async def handle_skip(_c: Any, _i: Identity) -> CommandResult:
        executed.append("skip")
        return CommandResult(True, "Skipped to next track.")

    router.register("skip", handle_skip)
    disposer = BrainDisposer(router)

    call_num = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        body = json.loads(request.content.decode("utf-8"))
        if call_num == 1:
            assert "tools" in body
            assert body["options"]["num_ctx"] == 65536
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_bot_command",
                                            "arguments": json.dumps({"command": "skip", "args": ""}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Right away, track skipped."}}]},
        )

    cfg = LlmSettings(backend="ollama", primary_url="http://mock.local/v1")
    secrets = Secrets("", "", "", "", "", "", "", "", "", "s")
    llm = LlmClient(cfg, secrets)
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    try:
        dj = Identity(source="ts_chat", uid="u1", name="DJ_Ace", web_role=Role.DJ)
        reply = await llm.chat("Could you skip this song?", session_key="s1", disposer=disposer, caller=dj)
        assert executed == ["skip"]
        assert "skipped" in reply.lower()
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_inotify_wait_for_fs_change_detects_new_file(tmp_path: Path) -> None:
    watch_dir = tmp_path / "drop"
    watch_dir.mkdir()

    async def writer() -> None:
        await asyncio.sleep(0.08)
        (watch_dir / "intel.md").write_text("# Intel\n", encoding="utf-8")

    task = asyncio.create_task(writer())
    changed = await wait_for_fs_change(watch_dir, timeout=2.0)
    await task
    assert changed is True


# ── Track B2, B4 & Track C (E1 OpsScribe, E2 OCR/Crew, E3 HUD, E4 Duplex, E5) ──


@pytest.mark.asyncio
async def test_ops_scribe_playlist_crud_hud_and_autofollow(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    try:
        # Seed a local track for playlist CRUD
        (runtime.paths.music_dir / "anthem.mp3").write_bytes(b"ID3")
        runtime.library.scan()

        admin = Identity(source="ts_chat", uid="u_admin", name="Commander", web_role=Role.ADMIN)

        # Track B4: Playlist CRUD
        r1 = await runtime.router.dispatch_text("!playlist create OpsMix", admin)
        assert r1 is not None and r1.ok
        r2 = await runtime.router.dispatch_text("!playlist add OpsMix local:anthem.mp3", admin)
        assert r2 is not None and r2.ok
        r3 = await runtime.router.dispatch_text("!playlist show OpsMix", admin)
        assert r3 is not None and "anthem" in r3.reply
        r4 = await runtime.router.dispatch_text("!playlist remove OpsMix 1", admin)
        assert r4 is not None and r4.ok
        r5 = await runtime.router.dispatch_text("!playlist delete OpsMix", admin)
        assert r5 is not None and r5.ok

        # E1: Ops Scribe (`!op start` -> passive Whisper transcript tap -> `!op note` -> `!op end`)
        runtime.settings.llm.enabled = False  # deterministic offline synthesis fallback
        op_start = await runtime.router.dispatch_text("!op start Pyro Convoy", admin)
        assert op_start is not None and op_start.ok
        runtime._speaker_names[11] = "Vance"
        await runtime._on_voice_transcript_tap(11, "Contact bearing 040, two Gladius inbound")
        op_note = await runtime.router.dispatch_text("!op note Splashed lead bandit", admin)
        assert op_note is not None and op_note.ok
        op_end = await runtime.router.dispatch_text("!op end", admin)
        assert op_end is not None and op_end.ok
        assert op_end.data is not None
        assert str(op_end.data["doctrine_source"]).startswith("aars/")
        # Verify the generated AAR is immediately searchable in rank-gated Doctrine!
        docs = runtime.db.list_doctrine_docs({"unclassified", "org"})
        assert any(d["source"] == op_end.data["doctrine_source"] for d in docs)

        # Track B2: Presence auto_follow & idle_channel target selection
        clients = [
            {"id": 1, "channel_id": 10, "client_type": 0, "nickname": "Bot"},
            {"id": 2, "channel_id": 20, "client_type": 0, "nickname": "PilotA"},
            {"id": 3, "channel_id": 20, "client_type": 0, "nickname": "PilotB"},
        ]
        channels = [{"id": 10, "name": "AFK"}, {"id": 20, "name": "Ops Alpha"}]
        cid, cname = pick_autofollow_target(
            clients, channels, self_client_id=1, current_channel_id=10, auto_follow=True, idle_channel="AFK"
        )
        assert cid == 20 and cname is None
        # When humans leave Ops Alpha (#20), bot returns to idle_channel AFK (#10)
        bot_in_20 = [{"id": 1, "channel_id": 20, "client_type": 0, "nickname": "Bot"}]
        cid_idle, _ = pick_autofollow_target(
            bot_in_20, channels, self_client_id=1, current_channel_id=20, auto_follow=True, idle_channel="AFK"
        )
        assert cid_idle == 10

        # E3: TsHudSynchronizer formatting
        runtime.db.create_work_order("Quantanium", 64, [{"item": "Quantanium", "qty": 64}], created_by="Commander")
        hud = TsHudSynchronizer(runtime.ipc, runtime.db)
        cdesc, topic, ch_desc = hud.format_hud(
            settings=AppSettings(hud=HudSettings(enabled=True, hud_channel_id=20)),
            player_snap=runtime.music.snapshot(),
            radio_status=runtime.radio.status(),
            op_status={"active": True, "name": "Pyro", "entries": 4},
        )
        assert "WOs: 1" in cdesc and "OP: Pyro" in cdesc
        assert "Quantanium" in ch_desc and len(topic) <= 80
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_vision_ocr_terminal_pricer_and_crew_wing_planner(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    try:
        md = """# Fleet
## Vance
- 1x MISC Prospector
## Zara
- 1x Crusader C2 Hercules
## Rook
- 1x Aegis Gladius
"""
        sync_ship_list_to_db(runtime.db, md)
        plan = plan_wing_composition(runtime.db, "mining", online_nicknames=["Vance", "Zara", "Rook"])
        assert plan["ok"] is True
        assert plan["online_matched"] is True
        roles = {a["pilot"]: a["role"] for a in plan["assignments"]}
        assert roles == {"Vance": "mining", "Zara": "cargo", "Rook": "combat"}

        # E2: Vision OCR Terminal Pricer -> !trade prioritizes fresh OCR snapshot
        async def fake_vision(_img: bytes, _mime: str, _prompt: str) -> dict[str, Any]:
            return {
                "terminal_name": "TDD Area18",
                "type": "commodity",
                "game_version": "4.1",
                "prices": [{"commodity": "Bexalite", "price_buy": None, "price_sell": 49500, "scu_stock": 120}],
            }

        runtime.llm.vision_extract_json = fake_vision  # type: ignore[method-assign]
        snap = await runtime.economy.ingest_terminal_screenshot(
            b"\x89PNG\r\n\x1a\nfake", "image/png", llm=runtime.llm, source="test", created_by="Vance"
        )
        assert snap is not None and snap["terminal_name"] == "TDD Area18"
        trade = await runtime.economy.lookup_trade_commodity("Bexalite")
        assert trade["source"] == "terminal_ocr"
        assert trade["prices"][0]["price_sell"] == 49500
    finally:
        await runtime.stop()


def test_two_speakers_mix_into_one_frame_instead_of_stacking() -> None:
    """Overlapping talkers must be summed, not played one after the other.

    Sending both frames in series makes the model hear two seconds of audio
    for every one second of wall time, which is the lag when two people talk.
    """
    left = struct.pack("<4h", 1000, 1000, 1000, 1000)
    right = struct.pack("<4h", 2000, 2000, 2000, 2000)
    mixer = SpeakerFrameMixer()
    mixer.push(1, left)
    mixer.push(2, right)
    mixed = mixer.take()
    assert mixed == struct.pack("<4h", 3000, 3000, 3000, 3000)
    assert mixer.take() is None


def test_one_speaker_frame_passes_through_unchanged() -> None:
    frame = struct.pack("<4h", 1000, -1000, 0, 50)
    mixer = SpeakerFrameMixer()
    mixer.push(7, frame)
    assert mixer.take() == frame


def test_overlapping_samples_clip_instead_of_wrapping() -> None:
    mixer = SpeakerFrameMixer()
    mixer.push(1, struct.pack("<1h", 30000))
    mixer.push(2, struct.pack("<1h", 30000))
    assert struct.unpack("<1h", mixer.take() or b"")[0] == 32767


def test_a_later_frame_from_the_same_speaker_replaces_the_earlier_one() -> None:
    mixer = SpeakerFrameMixer()
    mixer.push(1, struct.pack("<2h", 1, 1))
    mixer.push(1, struct.pack("<2h", 2, 2))
    assert mixer.take() == struct.pack("<2h", 2, 2)
    assert mixer.take() is None


@pytest.mark.asyncio
async def test_duplex_voice_engine_rfc6455_websocket_s2s_and_barge_in(tmp_path: Path) -> None:
    """E4: Spin up a real local RFC 6455 WebSocket server and verify DuplexVoiceEngine end-to-end."""
    ws_guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    rx_audio_events: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []

    def ws_frame(opcode: int, payload: bytes) -> bytes:
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(n)
        else:
            header.append(126)
            header.extend(struct.pack("!H", n))
        return bytes(header) + payload

    async def read_client_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
        b0, b1 = await reader.readexactly(2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await reader.readexactly(2))
        mask_key = await reader.readexactly(4) if masked else b"\x00\x00\x00\x00"
        raw = bytearray(await reader.readexactly(length))
        if masked:
            for i in range(length):
                raw[i] ^= mask_key[i & 3]
        return opcode, bytes(raw)

    async def handle_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await reader.readuntil(b"\r\n\r\n")
            m = re.search(rb"Sec-WebSocket-Key:\s*([^\r\n]+)", req, re.IGNORECASE)
            assert m is not None
            accept = base64.b64encode(
                hashlib.sha1(m.group(1).strip() + ws_guid.encode(), usedforsecurity=False).digest()
            ).decode()
            writer.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            await writer.drain()

            # Read first RX audio frame from speaker (`input_audio_buffer.append`)
            op1, p1 = await read_client_frame(reader)
            ev = json.loads(p1)
            assert op1 == 0x1 and ev["type"] == "input_audio_buffer.append"
            rx_audio_events.append(ev)

            # Emit a tool_call + binary TX PCM audio + transcript + turn_end back to DuplexVoiceEngine!
            tc = json.dumps(
                {
                    "type": "tool_call",
                    "call_id": "c1",
                    "speaker_id": 5,
                    "name": "skip",
                    "args": "",
                }
            ).encode()
            writer.write(ws_frame(0x1, tc))
            pcm_reply = struct.pack("<480h", *([3000] * 480))
            writer.write(ws_frame(0x2, pcm_reply))
            tr = json.dumps({"type": "transcript", "speaker_id": 5, "text": "Target sighted"}).encode()
            writer.write(ws_frame(0x1, tr))
            await writer.drain()

            # Receive tool_result from DuplexVoiceEngine
            while True:
                op_next, p_next = await read_client_frame(reader)
                if op_next == 0x1:
                    msg = json.loads(p_next)
                    if msg.get("type") == "tool_result":
                        tool_results.append(msg)
                        break

            writer.write(ws_frame(0x1, b'{"type":"turn_end"}'))
            await writer.drain()
            await asyncio.sleep(0.2)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            # Expected when DuplexVoiceEngine closes the test WebSocket on teardown
            return
        finally:
            writer.close()

    server = await asyncio.start_server(handle_ws, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    ipc = MediaIpcClient(tmp_path / "unused.sock")
    bus_b_chunks: list[bytes] = []
    flushed = 0
    tapped: list[tuple[int, str]] = []

    async def fake_push_pcm(_uid: int, pcm: bytes, sample_rate: int = 24000, channels: int = 1) -> bool:
        assert sample_rate == 24000 and channels == 1
        bus_b_chunks.append(pcm)
        return True

    async def fake_flush() -> bool:
        nonlocal flushed
        flushed += 1
        return True

    async def fake_duck(_a: bool, _v: float = 15.0) -> bool:
        return True

    async def fake_end(_uid: int) -> bool:
        return True

    ipc.push_voice_pcm = fake_push_pcm  # type: ignore[method-assign]
    ipc.flush_voice = fake_flush  # type: ignore[method-assign]
    ipc.set_duck = fake_duck  # type: ignore[method-assign]
    ipc.end_voice_utterance = fake_end  # type: ignore[method-assign]

    async def on_tool(spk: int, name: str, raw_args: str) -> str:
        assert spk == 5 and name == "skip" and raw_args == ""
        return "Skipped track."

    async def on_tap(spk: int, text: str) -> None:
        tapped.append((spk, text))

    cfg = VoiceSettings(mode="duplex", duplex_ws_url=f"ws://127.0.0.1:{port}/v1/duplex", duplex_parallel_stt=False)
    duplex = DuplexVoiceEngine(cfg, ipc, on_tool_call=on_tool, on_transcript=on_tap)
    duplex.start()
    try:
        for _ in range(30):
            if duplex._ws_connected:
                break
            await asyncio.sleep(0.02)
        assert duplex._ws_connected is True

        loud_20ms = struct.pack("<320h", *([8000] * 320))
        duplex.note_transcript(5, "Moneypenny")
        await duplex.push_rx_pcm(5, False, loud_20ms)

        for _ in range(40):
            if tool_results and bus_b_chunks and tapped:
                break
            await asyncio.sleep(0.02)

        assert len(rx_audio_events) >= 1
        assert len(bus_b_chunks) == 1
        assert tool_results[0]["output"] == "Skipped track."
        assert tapped == [(5, "Target sighted")]

        # 160 ms of sustained speech cancels. One 20 ms frame, and 140 ms, do not.
        duplex._bot_speaking = True
        for _ in range(7):
            await duplex.push_rx_pcm(5, False, loud_20ms)
        assert flushed == 0
        await duplex.push_rx_pcm(5, False, loud_20ms)
        assert flushed >= 1
    finally:
        await duplex.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_duplex_connect_drops_pcm_queued_while_the_socket_was_down(tmp_path: Path) -> None:
    """PCM queued during a disconnect must not be dumped into the new socket."""
    ws_guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    rx_audio: list[bytes] = []

    async def read_client_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
        b0, b1 = await reader.readexactly(2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await reader.readexactly(2))
        mask_key = await reader.readexactly(4) if masked else b"\x00\x00\x00\x00"
        raw = bytearray(await reader.readexactly(length))
        if masked:
            for i in range(length):
                raw[i] ^= mask_key[i & 3]
        return opcode, bytes(raw)

    async def handle_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await reader.readuntil(b"\r\n\r\n")
            m = re.search(rb"Sec-WebSocket-Key:\s*([^\r\n]+)", req, re.IGNORECASE)
            assert m is not None
            accept = base64.b64encode(
                hashlib.sha1(m.group(1).strip() + ws_guid.encode(), usedforsecurity=False).digest()
            ).decode()
            writer.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            _op, payload = await read_client_frame(reader)
            rx_audio.append(base64.b64decode(json.loads(payload)["audio"]))
        except (asyncio.IncompleteReadError, ConnectionResetError):
            return
        finally:
            writer.close()

    ipc = MediaIpcClient(tmp_path / "unused.sock")
    cfg = VoiceSettings(mode="duplex", duplex_ws_url="ws://127.0.0.1:9/v1/duplex", duplex_parallel_stt=False)
    duplex = DuplexVoiceEngine(cfg, ipc)
    duplex.start()
    duplex.note_transcript(3, "Moneypenny")
    stale = struct.pack("<320h", *([1000] * 320))
    live = struct.pack("<320h", *([2000] * 320))
    try:
        for _ in range(8):
            await duplex.push_rx_pcm(3, False, stale)
        server = await asyncio.start_server(handle_ws, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        duplex.settings.duplex_ws_url = f"ws://127.0.0.1:{port}/v1/duplex"
        try:
            for _ in range(50):
                if duplex._ws_connected:
                    break
                await asyncio.sleep(0.05)
            assert duplex._ws_connected is True
            await duplex.push_rx_pcm(3, False, live)
            for _ in range(40):
                if rx_audio:
                    break
                await asyncio.sleep(0.02)
            assert rx_audio == [live]
        finally:
            await duplex.close()
            server.close()
            await server.wait_closed()
    finally:
        if not duplex._stop.is_set():
            await duplex.close()


def test_web_console_audio_stream_uploads_and_full_settings(tmp_path: Path) -> None:
    """E5 + Track B7: Verify /api/health llm_model, /api/audio/stream WAV, uploads, and settings/rights save."""
    runtime = _make_runtime(tmp_path)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    # S7: /api/health exposes llm_model
    h = client.get("/api/health").json()
    assert h["llm_model"] == runtime.settings.llm.primary_model

    # Setup admin
    client.post(
        "/setup",
        data={"username": "admin", "password": "StrongPassword123!", "ts_nickname": "AdminTS"},
        follow_redirects=False,
    )
    home = client.get("/")
    assert "/api/audio/stream" in home.text
    csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', home.text).group(1)  # type: ignore[union-attr]
    hdrs = {"X-CSRF-Token": csrf}

    # E5: /api/audio/stream?fmt=wav&max_frames=2 returns valid 44-byte RIFF/WAVE header + 2 * 3840 PCM bytes
    r_wav = client.get("/api/audio/stream?fmt=wav&max_frames=2")
    assert r_wav.status_code == 200
    assert r_wav.headers["content-type"].startswith("audio/wav")
    assert r_wav.content[:4] == b"RIFF" and r_wav.content[8:12] == b"WAVE"
    assert len(r_wav.content) == 44 + (2 * 3840)

    # Track B7: Upload audio file + Markdown doctrine file
    r_up_aud = client.post(
        "/actions/library/upload",
        headers=hdrs,
        files={"file": ("theme_song.mp3", io.BytesIO(b"ID3DATA"), "audio/mpeg")},
    )
    assert r_up_aud.status_code == 200 and "theme_song.mp3" in r_up_aud.text
    assert any(t.track_key == "local:uploads/theme_song.mp3" for t in runtime.library.search("theme_song"))

    md_doc = b"---\ntitle: Uploaded SOP\nclassification: org\n---\n# Uploaded SOP\nStay on comms.\n"
    r_up_doc = client.post(
        "/actions/doctrine/upload",
        headers=hdrs,
        data={"subdir": "ops"},
        files={"file": ("comms_sop.md", io.BytesIO(md_doc), "text/markdown")},
    )
    assert r_up_doc.status_code == 200 and "ops/comms_sop.md" in r_up_doc.text

    # Full Settings + Rights save
    r_save = client.post(
        "/actions/settings/save",
        headers=hdrs,
        data={
            "_checkboxes_present": "1",
            "bot_nickname": "ColonelPenny",
            "llm_enabled": "on",
            "llm_max_tokens": "8192",
            "music_blocked_genres": "rap, trap",
            "voice_user_aliases": "battle stations = !op start Battle Stations",
        },
    )
    assert r_save.status_code == 200
    assert runtime.settings.bot_nickname == "ColonelPenny"
    assert runtime.settings.llm.max_tokens == 8192
    assert runtime.settings.music.blocked_genres == ["rap", "trap"]
    assert runtime.settings.voice.user_aliases == {"battle stations": "!op start Battle Stations"}
    assert runtime.settings.auto_follow is False

    r_rights = client.post(
        "/actions/settings/save",
        headers=hdrs,
        data={
            "_rights_present": "1",
            "rights_default_deny": "on",
            "admin_server_groups": "Server Admin, Fleet Admiral",
        },
    )
    assert r_rights.status_code == 200
    assert "Fleet Admiral" in runtime.settings.rights.admin_server_groups
    runtime.db.close()
