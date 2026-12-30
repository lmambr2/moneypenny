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
