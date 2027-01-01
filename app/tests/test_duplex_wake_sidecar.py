"""Option 1 duplex tests: wake gating, pre-roll flush, paced forcing, DTX flush, and zero sidecar LLM."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from moneypenny.brain import strip_thinking
from moneypenny.config import AppSettings, LlmSettings, RuntimePaths, Secrets, VoiceSettings
from moneypenny.control import ParsedCommand
from moneypenny.duplex_gate import _SP_SPACE, PendingText
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.personaplex_duplex_server import (
    FRAME_24K,
    QUIET_BEFORE_SILENCE_S,
    DuplexSession,
)
from moneypenny.rights import Identity, Role
from moneypenny.runtime import AppRuntime
from moneypenny.voice import DuplexVoiceEngine, SidecarReply, clean_for_speech


class _Hold:
    def done(self) -> bool:
        return False


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, obj: dict) -> None:
        self.sent.append(obj)


def _engine(on_sidecar=None, **voice_kw) -> DuplexVoiceEngine:
    ipc = MagicMock(spec=MediaIpcClient)
    ipc.flush_voice = AsyncMock()
    ipc.set_duck = AsyncMock()
    ipc.next_utterance_id = MagicMock(return_value=1)
    ipc.push_voice_pcm = AsyncMock()
    ipc.end_voice_utterance = AsyncMock()
    voice_kw.setdefault("duplex_parallel_stt", False)
    cfg = VoiceSettings(
        mode="duplex",
        silero_vad_path="",
        **voice_kw,
    )
    engine = DuplexVoiceEngine(cfg, ipc, on_sidecar=on_sidecar)
    engine._supervisor_task = _Hold()  # type: ignore[assignment]
    engine._ws_connected = True
    engine._ws = _FakeWs()  # type: ignore[assignment]
    return engine


@pytest.mark.asyncio
async def test_audio_is_held_until_moneypenny_is_said_even_when_alone() -> None:
    engine = _engine()
    engine.set_channel_human_count(1)
    pcm = b"\x01\x00" * 320
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 0
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 0
    engine.note_transcript(1, "Moneypenny")
    # Pre-roll flushed the 2 earlier frames in FIFO order.
    assert engine._rx_queue.qsize() == 2
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 3
    await engine.push_rx_pcm(2, False, pcm)
    assert engine._rx_queue.qsize() == 3


@pytest.mark.asyncio
async def test_preroll_flushes_24k_and_downsamples_16k_for_spotter() -> None:
    seen_len: list[int] = []

    class _Spotter:
        def __init__(self) -> None:
            self.calls = 0

        def feed(self, _spk: int, pcm_16k: bytes) -> str | None:
            self.calls += 1
            seen_len.append(len(pcm_16k))
            return "moneypenny" if self.calls == 2 else None

        def flush(self, _spk: int) -> str | None:
            return None

        def remove_speaker(self, _spk: int) -> None:
            return None

    engine = _engine()
    engine._spotter = _Spotter()
    f1 = b"\x11\x00" * 480  # 20 ms at 24 kHz
    f2 = b"\x22\x00" * 480
    await engine.push_rx_pcm(7, False, f1, sample_rate=24000)
    assert engine._rx_queue.qsize() == 0
    await engine.push_rx_pcm(7, False, f2, sample_rate=24000)
    # Both 24 kHz frames flushed once without duplication.
    assert engine._rx_queue.qsize() == 2
    assert engine._rx_queue.get_nowait() == (7, f1, 24000)
    assert engine._rx_queue.get_nowait() == (7, f2, 24000)
    # Spotter received 16 kHz (320 samples = 640 bytes), not 24 kHz.
    assert seen_len == [640, 640]


@pytest.mark.asyncio
async def test_dtx_flushes_spotter_and_short_sidecar_command() -> None:
    flushed_spotter: list[int] = []
    scheduled: list[int] = []

    class _Spotter:
        def feed(self, _spk: int, _pcm: bytes) -> str | None:
            return None

        def flush(self, spk: int) -> str | None:
            flushed_spotter.append(spk)
            return "moneypenny"

        def remove_speaker(self, _spk: int) -> None:
            return None

    engine = _engine(duplex_parallel_stt=True)
    engine._spotter = _Spotter()
    engine._preroll_push(3, b"\x05\x00" * 320, 16000)
    from moneypenny.voice import _SpeakerBuffer

    buf = engine._buffers.setdefault(3, _SpeakerBuffer())
    buf.in_speech = True
    buf.pcm.extend(b"\x01\x00" * 3200)  # 200 ms == 6400 bytes
    engine._schedule_sidecar_flush = lambda spk, _b: scheduled.append(spk)  # type: ignore[method-assign]

    await engine.push_rx_pcm(3, True, b"", sample_rate=16000)
    assert flushed_spotter == [3]
    assert engine._lease_speaker_id == 3
    assert engine._rx_queue.qsize() == 1
    assert scheduled == [3]


def test_pending_text_push_paced_pieces_spaces_words_and_ends_with_pad() -> None:
    queue = PendingText()
    queue.push_paced_pieces([(10, f"{_SP_SPACE}Right"), (11, "."), (12, f"{_SP_SPACE}Done")], tail_pad_frames=5)
    tokens: list[int] = []
    while (tok := queue.pop_forced()) is not None:
        tokens.append(tok)
    assert tokens[0] == 10
    assert 3 in tokens
    # Word onset before "Done" (12) gets EPAD (0) after PAD (3).
    idx_done = tokens.index(12)
    assert tokens[idx_done - 1] == 0
    assert tokens[idx_done - 2] == 3
    # Phrase ends with trailing PAD (3), never trailing EPAD (0).
    assert tokens[-5:] == [3, 3, 3, 3, 3]
    assert tokens[-1] != 0


def test_duplex_session_inject_resets_and_holds_partial_packet_wait() -> None:
    resets = {"count": 0}
    seen_forced: list[int | None] = []

    def _step(_frame, forced):
        seen_forced.append(forced)
        if forced not in (None, 3):
            return forced, [0.2] * FRAME_24K
        return 3, [0.0] * FRAME_24K

    session = DuplexSession(
        _step,
        encode_pieces=lambda _text: [(42, f"{_SP_SPACE}Skipped")],
        on_reset=lambda: resets.__setitem__("count", resets["count"] + 1),
    )
    session.push_pcm(b"\x10\x00" * 480, 24000)  # partial 20 ms frame
    now = session._last_pcm_at or 0.0
    wait_s = session.next_step_wait(now - 0.1, now)
    assert wait_s == pytest.approx(QUIET_BEFORE_SILENCE_S, abs=0.02)

    session.handle_json({"type": "inject_tool_answer", "filler": "Right.", "text": "Skipped."})
    assert resets["count"] == 1
    assert session._buf == []
    assert session.pending.has_tokens() is True
    # Drain forced tokens: filler + answer include PAD (3) and finish cleanly with response.done.
    kinds: list[str] = []
    for _ in range(40):
        kinds.extend(ev["kind"] for ev in session.step_due())
        if not session.pending.has_tokens() and not session.gate.speaking:
            break
    assert 3 in seen_forced
    assert "pcm" in kinds
    assert "response.done" in kinds


@pytest.mark.asyncio
async def test_sidecar_llm_disabled_by_default_and_deterministic_commands_still_run(tmp_path: Path) -> None:
    settings = AppSettings(
        voice=VoiceSettings(mode="duplex", silero_vad_path="", duplex_parallel_stt=False)
    )
    assert settings.voice.duplex_sidecar_llm is False
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "mp.db",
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
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="",
        session_secret="sec",
    )
    rt = AppRuntime(paths, secrets)
    rt.settings = settings
    rt.ipc = MagicMock()
    rt.ipc.list_clients = AsyncMock(return_value=[{"id": 3, "nickname": "Boss", "server_groups": ["6"]}])
    rt.ipc.send_chat = AsyncMock(return_value=True)
    rt._stream_ai_turn = AsyncMock(side_effect=AssertionError("LLM must not be called!"))  # type: ignore[method-assign]
    rt.router.dispatch_text = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(reply="Skipped. **Now:** https://example.com/track `ok`")
    )
    try:
        # Conversational query returns None with zero LLM calls.
        conv = await rt._on_duplex_sidecar(3, "how are we looking tonight", None)
        assert conv is None
        rt.ipc.send_chat.assert_not_awaited()

        # Deterministic command still runs immediately and cleans URLs/markdown for speech.
        cmd_reply = await rt._on_duplex_sidecar(3, "skip", "!skip")
        assert isinstance(cmd_reply, SidecarReply)
        assert cmd_reply.spoken_text == "Skipped. Now: ok"
        assert "https://example.com/track" in cmd_reply.chat_text
        rt.router.dispatch_text.assert_awaited_once()
        rt.ipc.send_chat.assert_awaited_once()
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_sidecar_command_clears_stale_audio_and_injects_right_filler() -> None:
    async def on_sidecar(spk: int, payload: str, det_cmd: str | None) -> str:
        assert spk == 3 and payload == "skip" and det_cmd == "!skip"
        return "Skipped."

    engine = _engine(on_sidecar=on_sidecar)
    engine._preroll_push(3, b"\x01\x00" * 320, 16000)
    engine._enqueue_rx(3, b"\x02\x00" * 320, 16000)
    engine._bot_speaking = True
    engine._active_utterance = 4

    await engine.handle_sidecar_text(3, "Moneypenny skip")
    assert engine._rx_queue.empty()
    assert 3 not in engine._preroll
    engine.ipc.flush_voice.assert_awaited_once()  # type: ignore[attr-defined]
    assert engine._ws.sent[-1] == {  # type: ignore[attr-defined]
        "type": "inject_tool_answer",
        "text": "Skipped.",
        "filler": "Right.",
    }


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
    cfg = VoiceSettings(
        mode="duplex",
        duplex_ws_url="ws://127.0.0.1:9/v1/duplex",
        silero_vad_path="",
        duplex_parallel_stt=False,
    )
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


def _make_runtime(tmp_path: Path, **voice_kw) -> AppRuntime:
    voice_kw.setdefault("duplex_parallel_stt", False)
    settings = AppSettings(
        voice=VoiceSettings(mode="duplex", silero_vad_path="", **voice_kw)
    )
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "mp.db",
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
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="",
        session_secret="sec",
    )
    rt = AppRuntime(paths, secrets)
    rt.settings = settings
    rt.ipc = MagicMock()
    rt.ipc.list_clients = AsyncMock(return_value=[{"id": 3, "nickname": "Boss", "server_groups": ["6"]}])
    rt.ipc.send_chat = AsyncMock(return_value=True)
    return rt


@pytest.mark.asyncio
async def test_bare_doctrine_voice_posts_list_and_speaks_short_summary(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, duplex_sidecar_llm=True)
    rt.settings.llm.enabled = True
    try:
        full_list = "Accessible doctrine:\n- `fleet.md` [unclassified] (4 chunks)\n- `ops.md` [restricted] (2 chunks)"
        rt.router.dispatch_text = AsyncMock(return_value=SimpleNamespace(ok=True, reply=full_list))  # type: ignore[method-assign]
        res = await rt._on_duplex_sidecar(3, "doctrine", None)
        assert isinstance(res, SidecarReply)
        assert res.chat_text == full_list
        assert res.spoken_text == "I've posted the accessible doctrine list in chat. Which topic do you need?"
        rt.router.dispatch_text.assert_awaited_once()
        rt.ipc.send_chat.assert_awaited_once()
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_sidecar_llm_strips_thinking_and_keeps_full_max_tokens(tmp_path: Path) -> None:
    import httpx

    assert strip_thinking("<think>Internal plan</think>\nRight, stay in formation.") == "Right, stay in formation."
    assert strip_thinking("<think>truncated mid thought") == ""
    assert (
        clean_for_speech("<think>draft</think> Check `fleet.md` and [wiki](https://x) !ask")
        == "Check fleet.md and wiki"
    )

    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "<think>Verify wing doctrine first.</think>\nStay tight on your wing lead."
                        }
                    }
                ]
            },
        )

    rt = _make_runtime(tmp_path, duplex_sidecar_llm=True)
    llm_cfg = LlmSettings(
        enabled=True,
        primary_url="http://mock.local/v1",
        primary_model="inkling-2-mini-sq-10",
        max_tokens=512,
    )
    rt.settings.llm = llm_cfg
    rt.llm.settings = llm_cfg
    rt.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await rt._on_duplex_sidecar(3, "how should we fly tonight", None)
        assert isinstance(res, SidecarReply)
        assert res.chat_text == "Stay tight on your wing lead."
        assert res.spoken_text == "Stay tight on your wing lead."
        chat_payloads = [p for p in seen_payloads if "messages" in p]
        assert len(chat_payloads) == 1
        assert chat_payloads[0]["max_tokens"] == 512
        assert chat_payloads[0]["max_tokens"] != 90
        assert "1 to 2 short spoken British English sentences" in chat_payloads[0]["messages"][0]["content"]
    finally:
        await rt.llm.close()
        rt.db.close()


@pytest.mark.asyncio
async def test_cmd_doctrine_search_enforces_caller_clearance(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        (rt.paths.doctrine_dir / "public.md").write_text(
            "---\nclassification: unclassified\n---\n# Escort\n\nStay with the hauler.\n",
            encoding="utf-8",
        )
        (rt.paths.doctrine_dir / "secret.md").write_text(
            "---\nclassification: secret\n---\n# Black Ops\n\nSecret extraction vector.\n",
            encoding="utf-8",
        )
        await rt.doctrine.reindex_all()
        member = Identity(source="ts_voice", uid="m1", name="Member", web_role=Role.MEMBER)
        admin = Identity(source="ts_voice", uid="a1", name="Admin", web_role=Role.ADMIN)

        cmd = ParsedCommand(
            name="doctrine_search",
            args=("extraction", "vector"),
            raw_args="extraction vector",
        )
        mem_res = await rt._cmd_doctrine_search(cmd, member)
        assert mem_res.ok is True
        assert "Secret extraction vector" not in mem_res.reply
        assert "No accessible doctrine matches" in mem_res.reply

        adm_res = await rt._cmd_doctrine_search(cmd, admin)
        assert adm_res.ok is True
        assert "Secret extraction vector" in adm_res.reply
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_handle_sidecar_text_drops_stale_seq_and_skips_chat_only_flush() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_sidecar(_spk: int, _payload: str, _det: str | None) -> SidecarReply:
        started.set()
        await release.wait()
        return SidecarReply(chat_text="Late answer.", spoken_text="Late answer.")

    engine = _engine(on_sidecar=slow_sidecar)
    engine._bot_speaking = True
    engine._active_utterance = 2
    task = asyncio.create_task(engine.handle_sidecar_text(3, "Moneypenny what is doctrine"))
    await started.wait()
    # Simulate a new utterance onset while the sidecar was awaiting the LLM.
    engine._current_utterance_seq += 1
    release.set()
    await task
    engine.ipc.flush_voice.assert_not_awaited()  # type: ignore[attr-defined]
    assert engine._ws.sent == []  # type: ignore[attr-defined]

    async def chat_only(_spk: int, _payload: str, _det: str | None) -> SidecarReply:
        return SidecarReply(chat_text="Posted in chat only.", spoken_text=None)

    engine.on_sidecar = chat_only
    await engine.handle_sidecar_text(3, "Moneypenny list status")
    engine.ipc.flush_voice.assert_not_awaited()  # type: ignore[attr-defined]
    assert engine._ws.sent == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_duplex_supervisor_disconnect_clears_tx_hold_and_unducks(tmp_path: Path) -> None:
    ws_guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    async def handle_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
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
        # Hold open briefly until client closes or test drops connection.
        await asyncio.sleep(0.15)
        writer.close()

    server = await asyncio.start_server(handle_ws, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    ipc = MagicMock(spec=MediaIpcClient)
    ipc.end_voice_utterance = AsyncMock()
    ipc.set_duck = AsyncMock()
    ipc.flush_voice = AsyncMock()
    cfg = VoiceSettings(
        mode="duplex",
        duplex_ws_url=f"ws://127.0.0.1:{port}/v1/duplex",
        silero_vad_path="",
        duplex_parallel_stt=False,
    )
    duplex = DuplexVoiceEngine(cfg, ipc)
    duplex.start()
    try:
        for _ in range(40):
            if duplex._ws_connected:
                break
            await asyncio.sleep(0.02)
        assert duplex._ws_connected is True
        duplex._active_utterance = 9
        duplex._bot_speaking = True
        duplex._tx_hold.append((b"\x01\x00" * 100, 24000, 1))
        duplex._tx_primed = True
        duplex._barge_ms = 80.0
        duplex._tx_idle_event.clear()

        # Wait for server to drop the socket naturally so _duplex_supervisor finally runs.
        for _ in range(40):
            if not duplex._ws_connected:
                break
            await asyncio.sleep(0.02)
        assert duplex._ws_connected is False
        assert duplex._tx_hold == []
        assert duplex._tx_primed is False
        assert duplex._active_utterance == 0
        assert duplex._bot_speaking is False
        assert duplex._barge_ms == 0.0
        assert duplex._tx_idle_event.is_set() is True
        ipc.end_voice_utterance.assert_awaited_with(9)
        ipc.set_duck.assert_awaited_with(False)
    finally:
        await duplex.close()
        server.close()
        await server.wait_closed()

