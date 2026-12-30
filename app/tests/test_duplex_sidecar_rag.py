"""Duplex sidecar: a command does not wait on the model, and a RAG answer is injected."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import DuplexVoiceEngine


@pytest.fixture
def engine():
    ipc = MagicMock(spec=MediaIpcClient)
    ipc.flush_voice = AsyncMock()
    ipc.set_duck = AsyncMock()
    settings = VoiceSettings(
        mode="duplex",
        silero_vad_path="",
        wake_words=["moneypenny"],
        duplex_parallel_stt=False,
    )
    built = DuplexVoiceEngine(settings, ipc)
    ws = MagicMock()
    ws.send_json = AsyncMock()
    built._ws = ws
    built._ws_connected = True
    return built


@pytest.mark.asyncio
async def test_skip_injects_without_calling_the_model(engine):
    seen = {"model": False, "cmd": None}

    async def sidecar(_speaker_id, _payload, det_cmd):
        if det_cmd == "!skip":
            seen["cmd"] = det_cmd
            return "Skipped."
        seen["model"] = True
        return "should not run"

    engine.on_sidecar = sidecar
    await engine.handle_sidecar_text(3, "moneypenny skip")
    assert seen["cmd"] == "!skip"
    assert seen["model"] is False
    sent = engine._ws.send_json.await_args.args[0]
    assert sent["type"] == "inject_tool_answer"
    assert sent["text"] == "Skipped."
    assert sent["filler"] == "On it."


@pytest.mark.asyncio
async def test_rag_answer_is_injected_for_the_leased_speaker(engine):
    async def sidecar(_speaker_id, payload, det_cmd):
        assert det_cmd is None
        assert "doctrine" in payload
        return "Stay with your wing."

    engine.on_sidecar = sidecar
    await engine.handle_sidecar_text(4, "moneypenny what is the doctrine")
    sent = engine._ws.send_json.await_args.args[0]
    assert sent == {
        "type": "inject_tool_answer",
        "text": "Stay with your wing.",
        "filler": "Checking now.",
    }
    assert engine._lease_speaker_id == 4


@pytest.mark.asyncio
async def test_denied_answer_is_not_injected(engine):
    async def sidecar(_speaker_id, _payload, _det_cmd):
        return None

    engine.on_sidecar = sidecar
    await engine.handle_sidecar_text(4, "moneypenny what is the doctrine")
    engine._ws.send_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_speaker_feeds_sidecar_not_the_model(engine):
    engine.settings.duplex_parallel_stt = True
    engine._channel_human_count = 2
    engine.vad.is_speech = lambda _speaker_id, _pcm: True
    await engine.push_rx_pcm(9, False, b"\x01\x00" * 1600)
    assert engine._rx_queue.empty()
    assert len(engine._buffers[9].pcm) > 0
