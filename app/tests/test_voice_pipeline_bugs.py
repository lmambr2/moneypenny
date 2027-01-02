"""Live-tree voice bugs: onset, cancel, and the STT task cap."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import CascadedVoiceEngine, _SpeakerBuffer


class _FakeInput:
    def __init__(self, name: str) -> None:
        self.name = name


class _SpeechSession:
    """Silero stand-in: the first full 512-sample window is speech."""

    def get_inputs(self) -> list[_FakeInput]:
        return [_FakeInput("input"), _FakeInput("state"), _FakeInput("sr")]

    def run(self, _out: Any, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        assert feed["input"].shape == (1, 576)
        return [np.array([[0.9]], dtype=np.float32), np.zeros((2, 1, 128), dtype=np.float32)]


async def _no_utterance(_speaker: int, _text: str) -> None:
    return None


def _quiet_frame() -> bytes:
    # RMS 80, under the 500 energy gate, so a Silero-less fallback calls this silence.
    return struct.pack("<320h", *([80] * 320))


@pytest.mark.asyncio
async def test_quiet_onset_frame_is_kept_when_speech_starts(tmp_path: Path) -> None:
    engine = CascadedVoiceEngine(
        VoiceSettings(mode="cascaded"),
        MediaIpcClient(tmp_path / "media.sock"),
        _no_utterance,
    )
    engine.vad._session = _SpeechSession()
    frame = _quiet_frame()

    await engine.push_rx_pcm(3, False, frame)
    buf = engine._buffers[3]
    assert buf.in_speech is False
    assert len(buf.pcm) == 0

    await engine.push_rx_pcm(3, False, frame)

    assert buf.in_speech is True
    assert bytes(buf.pcm) == frame + frame
    await engine.close()


@pytest.mark.asyncio
async def test_interrupt_drops_the_sentence_not_yet_pushed(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    engine = CascadedVoiceEngine(VoiceSettings(mode="cascaded", tts_url=""), ipc, _no_utterance)
    engine.tts._voice = object()
    spoken: list[str] = []
    pushed: list[bytes] = []

    def fake_synth(sentence: str) -> tuple[bytes, int]:
        spoken.append(sentence)
        return b"\x01\x00" * 20, 22050

    async def fake_push(_uid: int, pcm: bytes, sample_rate: int = 22050, channels: int = 1) -> bool:
        del sample_rate, channels
        pushed.append(pcm)
        return True

    async def fake_ok(*_args: object, **_kwargs: object) -> bool:
        return True

    engine.tts.synthesize_pcm = fake_synth  # type: ignore[method-assign]
    ipc.push_voice_pcm = fake_push  # type: ignore[method-assign]
    ipc.end_voice_utterance = fake_ok  # type: ignore[method-assign]
    ipc.flush_voice = fake_ok  # type: ignore[method-assign]

    class _Stream:
        def __init__(self) -> None:
            self.n = 0
            self.closed = False

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> str:
            self.n += 1
            if self.n == 1:
                return "Colonel, hold the line. "
            if self.n == 2:
                await engine.interrupt()
                return "The rest must stay quiet. "
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    stream = _Stream()
    text = await engine.speak_stream(stream)
    assert spoken == ["Colonel, hold the line."]
    assert len(pushed) == 1
    assert stream.closed is True
    assert "quiet" not in text
    await engine.close()


class _HangStt:
    def __init__(self) -> None:
        self.started = 0
        self.gate = asyncio.Event()

    async def transcribe(self, _audio: bytes) -> str:
        self.started += 1
        await self.gate.wait()
        return ""

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_stt_tasks_stay_capped(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    engine = CascadedVoiceEngine(VoiceSettings(mode="cascaded", tts_url=""), ipc, _no_utterance)
    engine.stt = _HangStt()  # type: ignore[assignment]
    audio = bytearray(b"\x01\x00" * 4000)
    try:
        for speaker in range(9):
            buf = _SpeakerBuffer()
            buf.pcm = bytearray(audio)
            engine._schedule_flush(speaker, buf)
        await asyncio.sleep(0)
        assert len(engine._tasks) <= 8
        assert engine.stt.started <= 2
    finally:
        for task in list(engine._tasks):
            task.cancel()
        await engine.close()
