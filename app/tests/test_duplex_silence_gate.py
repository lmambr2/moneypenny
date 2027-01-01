"""Silent PersonaPlex frames stay off Bus B, and response.done unducks."""

import asyncio
import base64
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.personaplex_duplex_server import (
    FRAME_24K,
    FRAME_PERIOD_S,
    MAX_BUFFERED_FRAMES,
    MAX_TURN_PCM_FRAMES,
    QUIET_BEFORE_SILENCE_S,
    DuplexSession,
    PersonaPlexBridge,
    frame_wait,
    resample_16k_to_24k,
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
    done_at = None
    for n in range(1, session.gate.hangover_frames + 2):
        events = session.push_pcm(frame, 24000)
        if "response.done" in [event["kind"] for event in events]:
            done_at = n
            break
    # One loud frame, then the hangover of quiet frames, and done on the last.
    assert done_at == session.gate.hangover_frames + 1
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
    kinds: list[list[str]] = []
    for _ in range(session.gate.hangover_frames + 1):
        kinds.append([event["kind"] for event in session.push_pcm(frame, 24000)])
    assert kinds[0] == ["pcm"]
    assert all(kind == ["pcm"] for kind in kinds[1:-1])
    assert kinds[-1] == ["pcm", "response.done"]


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


def test_buffer_pcm_caps_excess_backlog():
    session = DuplexSession(silence_step)
    frame = b"\x10\x00" * FRAME_24K
    for _ in range(MAX_BUFFERED_FRAMES + 3):
        session.buffer_pcm(frame, 24000)
    assert len(session._buf) == MAX_BUFFERED_FRAMES * FRAME_24K


@pytest.mark.asyncio
async def test_ping_responds_while_gpu_step_is_running_and_steps_share_one_worker_thread():
    loop_tid = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    worker_tids: list[int] = []

    def slow_step(_frame, _forced):
        worker_tids.append(threading.get_ident())
        entered.set()
        release.wait(timeout=2.0)
        return 3, [0.0] * FRAME_24K

    def on_reset():
        worker_tids.append(threading.get_ident())

    def on_close():
        worker_tids.append(threading.get_ident())

    bridge = PersonaPlexBridge(
        slow_step,
        host="127.0.0.1",
        port=0,
        ready=True,
        on_reset=on_reset,
        on_session_close=on_close,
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
        assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")

        writer.write(_ws_client_frame(0x2, b"\x10\x00" * FRAME_24K))
        await writer.drain()
        assert await asyncio.to_thread(entered.wait, 2.0)

        writer.write(_ws_client_frame(0x9, b"live"))
        await writer.drain()
        pong_op, pong_payload = await asyncio.wait_for(_ws_read_server_frame(reader), timeout=0.5)
        assert pong_op == 0xA
        assert pong_payload == b"live"

        writer.write(_ws_client_frame(0x1, json.dumps({"type": "session.reset"}).encode("utf-8")))
        await writer.drain()
        release.set()
        await asyncio.sleep(0.05)

        writer.write(_ws_client_frame(0x8, b""))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)

        assert len(worker_tids) >= 3
        assert set(worker_tids) != {loop_tid}
        assert len(set(worker_tids)) == 1
    finally:
        release.set()
        await bridge.close()


@pytest.mark.asyncio
async def test_burst_pcm_is_paced_at_one_frame_per_80ms_tick():
    step_times: list[float] = []
    done_three = asyncio.Event()
    loop = asyncio.get_running_loop()

    def record_step(_frame, _forced):
        step_times.append(time.perf_counter())
        if len(step_times) >= 3:
            loop.call_soon_threadsafe(done_three.set)
        return 3, [0.0] * FRAME_24K

    bridge = PersonaPlexBridge(record_step, host="127.0.0.1", port=0, ready=True)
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
        assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")

        writer.write(_ws_client_frame(0x2, b"\x10\x00" * (FRAME_24K * 3)))
        await writer.drain()
        await asyncio.wait_for(done_three.wait(), timeout=1.0)

        assert len(step_times) >= 3
        assert (step_times[1] - step_times[0]) >= 0.065
        assert (step_times[2] - step_times[1]) >= 0.065

        writer.write(_ws_client_frame(0x8, b""))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_cancel_bumps_generation_and_discards_inflight_speech_frame():
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_speaking_step(_frame, _forced):
        calls["n"] += 1
        if calls["n"] == 1:
            return 32, [0.2] * FRAME_24K
        entered.set()
        release.wait(timeout=2.0)
        return 32, [0.3] * FRAME_24K

    bridge = PersonaPlexBridge(slow_speaking_step, host="127.0.0.1", port=0, ready=True)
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
        assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")

        writer.write(_ws_client_frame(0x2, b"\x10\x00" * (FRAME_24K * 2)))
        await writer.drain()
        # First frame emits PCM, second enters slow_speaking_step.
        op1, _ = await _ws_read_server_frame(reader)
        assert op1 == 0x2
        assert await asyncio.to_thread(entered.wait, 2.0)

        writer.write(_ws_client_frame(0x1, json.dumps({"type": "response.cancel"}).encode("utf-8")))
        await writer.drain()
        op_done, payload_done = await _ws_read_server_frame(reader)
        assert op_done == 0x1
        assert json.loads(payload_done)["type"] == "response.done"

        release.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_ws_read_server_frame(reader), timeout=0.2)

        writer.write(_ws_client_frame(0x8, b""))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    finally:
        release.set()
        await bridge.close()


def test_next_step_wait_and_prepare_step_due_do_not_starve_while_speaking():
    session = DuplexSession(silence_step, turn_tail_frames=10)
    session.gate.speaking = True
    now = time.perf_counter()
    session._last_pcm_at = now
    session._buf.clear()

    wait_s = session.next_step_wait(now - FRAME_PERIOD_S, now)
    assert wait_s < QUIET_BEFORE_SILENCE_S
    assert wait_s == 0.0

    prepared = session.prepare_step_due()
    assert prepared is not None
    frame, _forced, kind = prepared
    assert len(frame) == FRAME_24K
    assert kind == "silence"


def test_stateful_resample_16k_to_24k_is_continuous_across_chunks():
    chunk1 = [float(i) / 320.0 for i in range(320)]
    chunk2 = [float(320 + i) / 320.0 for i in range(320)]
    out1 = resample_16k_to_24k(chunk1, prev=None)
    out2_stateful = resample_16k_to_24k(chunk2, prev=chunk1[-1])
    out2_reset = resample_16k_to_24k(chunk2, prev=None)
    assert len(out1) == 480
    assert len(out2_stateful) == 480
    # Stateful chunk starts from prev (chunk1[-1]) rather than jumping straight to chunk2[0].
    assert out2_stateful[0] == pytest.approx(chunk1[-1])
    assert out2_reset[0] == pytest.approx(chunk2[0])
    assert out2_stateful[1] == pytest.approx(chunk1[-1] + (chunk2[0] - chunk1[-1]) * (2.0 / 3.0))

