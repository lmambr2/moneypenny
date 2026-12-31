"""Wake word, Whisper sidecar, and British persona for full-duplex voice."""

from __future__ import annotations

import pytest

from moneypenny.config import LlmSettings, VoiceSettings
from moneypenny.voice import DuplexVoiceEngine


class _Hold:
    def done(self) -> bool:
        return False


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, obj: dict) -> None:
        self.sent.append(obj)


def _engine(on_sidecar=None) -> DuplexVoiceEngine:
    cfg = VoiceSettings(mode="duplex", duplex_parallel_stt=False)
    engine = DuplexVoiceEngine(cfg, None, on_sidecar=on_sidecar)
    engine._supervisor_task = _Hold()  # type: ignore[assignment]
    engine._ws_connected = True
    engine._ws = _FakeWs()
    return engine


@pytest.mark.asyncio
async def test_audio_is_held_until_moneypenny_is_said_even_when_alone() -> None:
    engine = _engine()
    pcm = b"\x01\x00" * 320
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 0
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 0
    engine.note_transcript(1, "Moneypenny")
    await engine.push_rx_pcm(1, False, pcm)
    assert engine._rx_queue.qsize() == 1
    await engine.push_rx_pcm(2, False, pcm)
    assert engine._rx_queue.qsize() == 1


@pytest.mark.asyncio
async def test_talk_without_the_name_does_not_open_a_lease() -> None:
    engine = _engine()
    engine.note_transcript(4, "play neon moon")
    assert engine._lease_speaker_id is None
    await engine.push_rx_pcm(4, False, b"\x01\x00" * 320)
    assert engine._rx_queue.qsize() == 0


@pytest.mark.asyncio
async def test_sidecar_injects_a_dj_answer_only_after_the_wake_word() -> None:
    seen: list[str] = []

    async def on_sidecar(speaker_id: int, payload: str, det_cmd: str | None) -> str:
        seen.append(f"{speaker_id}:{det_cmd}:{payload}")
        return "Quite. Neon Moon is on."

    engine = _engine(on_sidecar)
    await engine.handle_sidecar_text(3, "play neon moon")
    assert seen == []
    assert engine._ws.sent == []
    await engine.handle_sidecar_text(3, "Moneypenny play neon moon")
    assert seen == ["3:!play neon moon:play neon moon"]
    assert engine._lease_speaker_id == 3
    assert engine._ws.sent[-1]["type"] == "inject_tool_answer"
    assert engine._ws.sent[-1]["text"] == "Quite. Neon Moon is on."


def test_persona_keeps_british_mannerisms_and_does_not_claim_to_hear_the_music() -> None:
    prompt = LlmSettings().persona_prompt.lower()
    assert "whilst" in prompt
    assert "british" in prompt
    assert "do not hear" in prompt
