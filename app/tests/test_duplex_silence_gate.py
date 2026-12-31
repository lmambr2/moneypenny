"""Silent PersonaPlex frames stay off Bus B, and response.done unducks."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.personaplex_duplex_server import (
    FRAME_24K,
    DuplexSession,
    PersonaPlexBridge,
    silence_step,
)
from moneypenny.voice import DuplexVoiceEngine


def _loud_then_quiet():
    calls = {"n": 0}

    def step(_frame, _forced):
        calls["n"] += 1
        if calls["n"] == 1:
            return 5, [0.2] * FRAME_24K
        return 3, [0.0] * FRAME_24K

    return step


def test_unsupported_sample_rate_is_dropped():
    session = DuplexSession(silence_step)
    events = session.handle_json(
        {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(b"\x00\x00" * 160).decode("ascii"),
            "sample_rate": 8000,
        }
    )
    assert events == []


def test_non_numeric_sample_rate_is_dropped():
    session = DuplexSession(silence_step)
    events = session.handle_json(
        {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(b"\x00\x00" * 160).decode("ascii"),
            "sample_rate": "abc",
        }
    )
    assert events == []


def test_silent_frames_are_not_emitted():
    session = DuplexSession(silence_step)
    events = session.push_pcm(b"\x00\x00" * FRAME_24K, 24000)
    assert events == []


def test_hangover_then_response_done():
    session = DuplexSession(_loud_then_quiet())
    frame = b"\x00\x00" * FRAME_24K
    first = session.push_pcm(frame, 24000)
    assert [event["kind"] for event in first] == ["pcm"]
    second = session.push_pcm(frame, 24000)
    third = session.push_pcm(frame, 24000)
    fourth = session.push_pcm(frame, 24000)
    assert [event["kind"] for event in second] == ["pcm"]
    assert [event["kind"] for event in third] == ["pcm"]
    assert [event["kind"] for event in fourth] == ["pcm", "response.done"]


@pytest.mark.asyncio
async def test_response_done_unducks_bus_a():
    ipc = MagicMock(spec=MediaIpcClient)
    ipc.set_duck = AsyncMock()
    ipc.end_voice_utterance = AsyncMock()
    ipc.flush_voice = AsyncMock()
    engine = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", silero_vad_path="", duplex_parallel_stt=False),
        ipc,
    )
    engine._bot_speaking = True
    engine._active_utterance = 7

    class _Ws:
        def __init__(self) -> None:
            self._messages = [(1, json.dumps({"type": "response.done"}).encode()), None]

        async def recv_message(self):
            return self._messages.pop(0)

    await engine._ws_rx_pump(_Ws())
    ipc.set_duck.assert_awaited_with(False)
    ipc.end_voice_utterance.assert_awaited()


@pytest.mark.asyncio
async def test_health_reports_protocol_before_the_model_is_loaded():
    bridge = PersonaPlexBridge(silence_step, host="127.0.0.1", port=0, ready=False)
    port = await bridge.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        await writer.drain()
        body = await reader.read()
        writer.close()
        payload = json.loads(body.split(b"\r\n\r\n", 1)[1])
        assert payload["protocol"] == "moneypenny-duplex-v1"
        assert payload["ready"] is False
        assert payload["backend"] == "personaplex-7b"
    finally:
        await bridge.close()


def _ws_client_frame(opcode: int, payload: bytes) -> bytes:
    mask = b"\x01\x02\x03\x04"
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    else:
        header.append(0x80 | 126)
        header.extend(n.to_bytes(2, "big"))
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + mask + masked


async def _ws_read_server_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await asyncio.wait_for(reader.readexactly(2), timeout=3.0)
    opcode = head[0] & 0x0F
    length = head[1] & 0x7F
    if length == 126:
        length = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), timeout=3.0), "big")
    elif length == 127:
        length = int.from_bytes(await asyncio.wait_for(reader.readexactly(8), timeout=3.0), "big")
    payload = await asyncio.wait_for(reader.readexactly(length), timeout=3.0) if length else b""
    return opcode, payload


@pytest.mark.asyncio
async def test_input_text_auto_ticks_without_client_pcm_and_handles_ping():
    def _speak_when_forced(_frame, forced):
        if forced is not None:
            return forced, [0.1] * FRAME_24K
        return 3, [0.0] * FRAME_24K

    closed = {"count": 0}
    bridge = PersonaPlexBridge(
        _speak_when_forced,
        host="127.0.0.1",
        port=0,
        ready=True,
        kv_pin_prefix=48,
        encode=lambda _text: [7],
        on_session_close=lambda: closed.__setitem__("count", closed["count"] + 1),
    )
    port = await bridge.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        writer.write(
            (
                "GET /v1/duplex HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()
        resp = await reader.readuntil(b"\r\n\r\n")
        assert b"101 Switching Protocols" in resp

        # WebSocket Ping (0x9) must receive matching Pong (0xA).
        writer.write(_ws_client_frame(0x9, b"hb"))
        await writer.drain()
        pong_op, pong_payload = await _ws_read_server_frame(reader)
        assert pong_op == 0xA
        assert pong_payload == b"hb"

        # input_text with zero client PCM must auto-tick until response.done.
        msg = json.dumps({"type": "input_text", "text": "hello"}).encode("utf-8")
        writer.write(_ws_client_frame(0x1, msg))
        await writer.drain()

        pcm_frames = 0
        got_done = False
        for _ in range(12):
            op, payload = await _ws_read_server_frame(reader)
            if op == 0x2:
                pcm_frames += 1
            elif op == 0x1:
                ev = json.loads(payload.decode("utf-8"))
                if ev.get("type") == "response.done":
                    got_done = True
                    break
        assert pcm_frames >= 2
        assert got_done is True

        writer.write(_ws_client_frame(0x8, b""))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)
        assert closed["count"] == 1
    finally:
        await bridge.close()
