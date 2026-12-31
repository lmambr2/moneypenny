"""Silent PersonaPlex frames stay off Bus B, and response.done unducks."""

import asyncio
import base64
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.personaplex_duplex_server import (
    FRAME_24K,
    FRAME_PERIOD_S,
    MAX_TURN_PCM_FRAMES,
    DuplexSession,
    PersonaPlexBridge,
    frame_wait,
    silence_step,
)
from moneypenny.voice import DuplexVoiceEngine


def test_reply_clock_fits_the_gpu_step_inside_the_frame():
    started = 10.0
    # 28 ms is the measured step. The rest of the 80 ms frame is the wait.
    assert frame_wait(started, started + 0.028) == pytest.approx(FRAME_PERIOD_S - 0.028)
    # A step that already used the whole frame must not add another one.
    assert frame_wait(started, started + 0.090) == 0.0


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


def test_step_due_steps_buffered_speech_not_silence():
    seen: list[list[float]] = []

    def step(frame, _forced):
        seen.append(list(frame))
        return 3, [0.0] * FRAME_24K

    session = DuplexSession(step, turn_tail_frames=15)
    session.push_pcm(b"\x10\x00" * 480, 24000)
    assert seen == []
    session.step_due()
    assert len(seen) == 1
    assert seen[0][0] != 0.0
    assert seen[0][-1] == 0.0


def test_step_due_is_silent_only_when_the_buffer_is_empty():
    seen: list[list[float]] = []

    def step(frame, _forced):
        seen.append(list(frame))
        return 3, [0.0] * FRAME_24K

    session = DuplexSession(step, turn_tail_frames=2)
    session._tail_remaining = 1
    session.step_due()
    assert seen == [[0.0] * FRAME_24K]
    assert session._tail_remaining == 0


def test_step_due_waits_out_a_short_gap_before_inserting_silence():
    calls: list[float] = []

    def step(frame, _forced):
        calls.append(frame[0])
        return 3, [0.0] * FRAME_24K

    session = DuplexSession(step, turn_tail_frames=15)
    session.push_pcm(b"\x10\x00" * FRAME_24K, 24000)
    assert len(calls) == 1
    assert session.step_due() == []
    assert len(calls) == 1
    session._last_pcm_at = time.perf_counter() - 1.0
    session.step_due()
    assert len(calls) == 2
    assert calls[1] == 0.0


def test_a_speaking_turn_closes_after_one_short_answer():
    calls = {"n": 0}

    def step(_frame, _forced):
        calls["n"] += 1
        return 32, [0.2] * FRAME_24K

    session = DuplexSession(step, turn_tail_frames=15)
    session.push_pcm(b"\x10\x00" * 160, 16000)
    session._last_pcm_at = time.perf_counter() - 1.0
    session._tail_remaining = 15
    kinds: list[str] = []
    for _ in range(MAX_TURN_PCM_FRAMES + 20):
        events = session.step_due()
        kinds.extend(event["kind"] for event in events)
        if session._turn_closed:
            break
    assert kinds.count("pcm") == MAX_TURN_PCM_FRAMES
    assert kinds.count("response.done") == 1
    assert session._tail_remaining == 0
    assert session.has_pending_work() is False
    before = calls["n"]
    assert session.step_due() == []
    assert calls["n"] == before


def test_cancel_ends_the_turn_and_a_short_gap_does_not_restart_it():
    def step(_frame, _forced):
        return 32, [0.2] * FRAME_24K

    session = DuplexSession(step, turn_tail_frames=15)
    session.push_pcm(b"\x10\x00" * FRAME_24K, 24000)
    assert session.gate.speaking is True
    done = session.handle_json({"type": "response.cancel"})
    assert [event["kind"] for event in done] == ["response.done"]
    assert session.step_due() == []
    assert session.has_pending_work() is False
    # Packets still arriving are the same burst. She stays shut.
    again = session.push_pcm(b"\x10\x00" * FRAME_24K, 24000)
    assert [event["kind"] for event in again] == []
    assert session._turn_closed is True
    # After a real pause the next utterance may be answered.
    session._last_pcm_at = time.perf_counter() - 1.0
    session._heard_while_closed = True
    resumed = session.step_due()
    assert session._turn_closed is False
    assert any(event["kind"] == "pcm" for event in resumed)


def test_natural_done_does_not_keep_feeding_silence():
    session = DuplexSession(_loud_then_quiet(), turn_tail_frames=15)
    frame = b"\x00\x00" * FRAME_24K
    session.push_pcm(frame, 24000)
    session.push_pcm(frame, 24000)
    session.push_pcm(frame, 24000)
    fourth = session.push_pcm(frame, 24000)
    assert "response.done" in [event["kind"] for event in fourth]
    assert session._tail_remaining == 0
    assert session.gate.speaking is False
    assert session.has_pending_work() is False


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
