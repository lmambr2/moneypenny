"""Live-tree voice bugs: onset, cancel, duplex tail, barge-in, STT cap."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import CascadedVoiceEngine, DuplexVoiceEngine, _SpeakerBuffer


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
    engine = CascadedVoiceEngine(VoiceSettings(mode="cascaded"), ipc, _no_utterance)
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


def _loud_frame() -> bytes:
    return struct.pack("<320h", *([2000] * 320))


def _stub_ipc(ipc: MediaIpcClient) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"push": [], "duck": [], "flush": []}

    async def push(uid: int, pcm: bytes, sample_rate: int = 24000, channels: int = 1) -> bool:
        del sample_rate, channels
        seen["push"].append((uid, pcm))
        return True

    async def duck(active: bool, volume: float = 15.0) -> bool:
        del volume
        seen["duck"].append(active)
        return True

    async def flush() -> bool:
        seen["flush"].append(1)
        return True

    async def ok(*_args: object, **_kwargs: object) -> bool:
        return True

    ipc.push_voice_pcm = push  # type: ignore[method-assign]
    ipc.set_duck = duck  # type: ignore[method-assign]
    ipc.flush_voice = flush  # type: ignore[method-assign]
    ipc.end_voice_utterance = ok  # type: ignore[method-assign]
    return seen


@pytest.mark.asyncio
async def test_duplex_cancel_drops_audio_until_the_next_user_frame(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    seen = _stub_ipc(ipc)
    engine = DuplexVoiceEngine(VoiceSettings(mode="duplex", duplex_parallel_stt=False), ipc)
    engine._supervisor_task = asyncio.create_task(asyncio.sleep(3600))
    pcm = b"\x01\x00" * 20
    try:
        await engine.push_duplex_tx_pcm(pcm)
        await engine.interrupt()
        await engine.push_duplex_tx_pcm(pcm)
        assert len(seen["push"]) == 1
        assert True not in seen["duck"][1:]

        engine.note_transcript(4, "moneypenny status")
        await engine.push_rx_pcm(4, False, _loud_frame())
        await engine.push_duplex_tx_pcm(pcm)
        assert len(seen["push"]) == 2
    finally:
        engine._supervisor_task.cancel()
        await engine.close()


@pytest.mark.asyncio
async def test_barge_in_needs_sustained_speech(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    seen = _stub_ipc(ipc)
    engine = DuplexVoiceEngine(VoiceSettings(mode="duplex", duplex_parallel_stt=False), ipc)
    engine._supervisor_task = asyncio.create_task(asyncio.sleep(3600))
    engine.note_transcript(4, "moneypenny go")
    engine._bot_speaking = True
    frame = _loud_frame()
    try:
        for _ in range(7):
            await engine.push_rx_pcm(4, False, frame)
        assert seen["flush"] == []
        await engine.push_rx_pcm(4, False, frame)
        assert seen["flush"] == [1]
    finally:
        engine._supervisor_task.cancel()
        await engine.close()


@pytest.mark.asyncio
async def test_lease_open_frame_does_not_barge_in(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    seen = _stub_ipc(ipc)
    engine = DuplexVoiceEngine(VoiceSettings(mode="duplex", duplex_parallel_stt=False), ipc)
    engine._supervisor_task = asyncio.create_task(asyncio.sleep(3600))
    engine._bot_speaking = True

    class _Spotter:
        def feed(self, speaker_id: int, _pcm: bytes) -> str:
            engine.note_transcript(speaker_id, "moneypenny")
            return "moneypenny"

    engine._spotter = _Spotter()
    try:
        await engine.push_rx_pcm(4, False, _loud_frame())
        assert seen["flush"] == []
    finally:
        engine._supervisor_task.cancel()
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
    engine = CascadedVoiceEngine(VoiceSettings(mode="cascaded"), ipc, _no_utterance)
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


@pytest.mark.asyncio
async def test_sidecar_stt_tasks_stay_capped(tmp_path: Path) -> None:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    _stub_ipc(ipc)
    engine = DuplexVoiceEngine(VoiceSettings(mode="duplex"), ipc)
    engine._stt = _HangStt()  # type: ignore[assignment]
    audio = bytearray(b"\x01\x00" * 4000)
    try:
        for speaker in range(9):
            buf = _SpeakerBuffer()
            buf.pcm = bytearray(audio)
            engine._schedule_sidecar(speaker, buf)
        await asyncio.sleep(0)
        assert len(engine._sidecar_tasks) <= 8
        assert engine._stt.started <= 2
    finally:
        for task in list(engine._sidecar_tasks):
            task.cancel()
        await engine.close()
