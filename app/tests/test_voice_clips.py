"""#170 clip harness. Each wav is pushed as 20 ms frames through the real VAD.

Whisper is the local server. A machine without it skips the clips that need a transcript.
"""

from __future__ import annotations

import asyncio
import wave
from pathlib import Path
from typing import Literal

import httpx
import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import (
    CascadedVoiceEngine,
    DuplexVoiceEngine,
    extract_wake_payload,
    pop_complete_sentences,
    voice_command_shape_ok,
)

FIXTURES = Path(__file__).parent / "fixtures" / "voice"
_PIPER_CANDIDATES = (
    Path("/opt/moneypenny/models/piper/en_GB-cori-medium.onnx"),
    Path("/home/lane/Projects/moneypenny/models/piper/en_GB-cori-medium.onnx"),
)
_SILERO_CANDIDATES = (
    Path("/opt/moneypenny/models/silero/silero_vad.onnx"),
    Path("/home/lane/Projects/moneypenny/models/silero/silero_vad.onnx"),
)
PIPER = next((path for path in _PIPER_CANDIDATES if path.is_file()), None)
SILERO = next((path for path in _SILERO_CANDIDATES if path.is_file()), None)
WHISPER = "http://127.0.0.1:9000"
FRAME = 640  # 20 ms, 16 kHz, s16 mono
WAKES = ("moneypenny",)


def _whisper_up() -> bool:
    try:
        response = httpx.get(f"{WHISPER}/health", timeout=2)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


needs_whisper = pytest.mark.skipif(not _whisper_up(), reason="whisper-server is not on :9000")
needs_piper = pytest.mark.skipif(PIPER is None, reason="piper voice is not on this machine")


def _pcm(name: str) -> bytes:
    with wave.open(str(FIXTURES / name), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getframerate() == 16000
        assert handle.getsampwidth() == 2
        return handle.readframes(handle.getnframes())


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def advance(self, dt: float = 0.02) -> None:
        self.now += dt


class _Tape:
    def __init__(self) -> None:
        self.ducks: list[bool] = []
        self.flushes = 0
        self.payloads: list[str] = []
        self.transcripts: list[str] = []
        self.commands: list[str | None] = []

    async def on_utterance(self, _speaker: int, text: str) -> None:
        self.payloads.append(text)
        _accepted, command = voice_command_shape_ok(text)
        self.commands.append(command)

    async def on_transcript(self, _speaker: int, text: str) -> None:
        self.transcripts.append(text)


def _settings(mode: Literal["cascaded", "duplex"]) -> VoiceSettings:
    fields: dict[str, object] = {
        "mode": mode,
        "wake_words": ["moneypenny"],
        "whisper_url": WHISPER,
        "silence_ms": 650,
        "duplex_parallel_stt": False,
        "reply_in_voice": False,
    }
    if PIPER is not None:
        fields["piper_model_path"] = str(PIPER)
    if SILERO is not None:
        fields["silero_vad_path"] = str(SILERO)
    return VoiceSettings(**fields)  # type: ignore[arg-type]


async def _bind_ipc(ipc: MediaIpcClient, tape: _Tape) -> None:
    async def set_duck(on: bool, volume: float | None = None) -> bool:
        del volume
        tape.ducks.append(on)
        return True

    async def flush_voice() -> bool:
        tape.flushes += 1
        return True

    async def ok(*_args: object, **_kwargs: object) -> bool:
        return True

    ipc.set_duck = set_duck  # type: ignore[method-assign]
    ipc.flush_voice = flush_voice  # type: ignore[method-assign]
    ipc.push_voice_pcm = ok  # type: ignore[method-assign]
    ipc.end_voice_utterance = ok  # type: ignore[method-assign]


async def _drain(engine: CascadedVoiceEngine) -> None:
    while engine._tasks:
        await asyncio.gather(*list(engine._tasks))


async def _push(engine: object, speaker: int, pcm: bytes, clock: _Clock, trail_ms: int = 0) -> None:
    for offset in range(0, len(pcm), FRAME):
        clock.advance()
        await engine.push_rx_pcm(speaker, False, pcm[offset : offset + FRAME])  # type: ignore[attr-defined]
    silence = b"\x00" * FRAME
    for _ in range(trail_ms // 20):
        clock.advance()
        await engine.push_rx_pcm(speaker, False, silence)  # type: ignore[attr-defined]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    ticking = _Clock()
    monkeypatch.setattr("moneypenny.voice.time.monotonic", ticking.monotonic)
    monkeypatch.setattr("moneypenny.voice.time.time", ticking.time)
    return ticking


async def _cascaded(tmp_path: Path, tape: _Tape) -> CascadedVoiceEngine:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    await _bind_ipc(ipc, tape)
    return CascadedVoiceEngine(_settings("cascaded"), ipc, tape.on_utterance, on_transcript=tape.on_transcript)


async def _duplex(tmp_path: Path, tape: _Tape) -> DuplexVoiceEngine:
    ipc = MediaIpcClient(tmp_path / "media.sock")
    await _bind_ipc(ipc, tape)
    engine = DuplexVoiceEngine(_settings("duplex"), ipc, on_transcript=tape.on_transcript)

    async def parked() -> None:
        await asyncio.Event().wait()

    engine._supervisor_task = asyncio.create_task(parked())
    return engine


async def _reply_continues(engine: CascadedVoiceEngine) -> list[str]:
    spoken: list[str] = []

    def fake_synth(sentence: str) -> tuple[bytes, int]:
        spoken.append(sentence)
        return b"\x01\x00" * 20, 22050

    engine.tts.synthesize_pcm = fake_synth  # type: ignore[method-assign]
    await engine.speak("Hold the line. Then continue.")
    return spoken


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_01_skip_track_payload(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("01_skip.wav"), clock, trail_ms=800)
    await _drain(engine)
    assert tape.payloads == ["skip track"], tape.transcripts
    await engine.close()


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_02_name_then_pause_does_not_dispatch(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("02_pause.wav"), clock, trail_ms=800)
    await _drain(engine)
    named = [text for text in tape.transcripts if extract_wake_payload(text, WAKES) == ""]
    followup = [text for text in tape.transcripts if extract_wake_payload(text, WAKES) is None]
    assert named, tape.transcripts
    assert any("laranite" in text.lower() for text in followup), tape.transcripts
    assert tape.payloads == []
    assert True not in tape.ducks
    await engine.close()


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_03_noise_then_command(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("03_noise.wav"), clock, trail_ms=800)
    await _drain(engine)
    assert tape.payloads == ["skip track"], tape.transcripts
    assert all("skip" not in text.lower() or text == tape.transcripts[-1] for text in tape.transcripts)
    await engine.close()


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_04_split_command_stays_two_utterances(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("04_split.wav"), clock, trail_ms=800)
    await _drain(engine)
    lowered = [text.lower() for text in tape.transcripts]
    assert any("buy price" in text and "beryl" not in text for text in lowered), tape.transcripts
    assert any("beryl" in text and "orison" in text for text in lowered), tape.transcripts
    for text in tape.transcripts:
        payload = extract_wake_payload(text, WAKES)
        if payload is not None:
            assert "beryl" not in payload
            assert "orison" not in payload
    assert not any("beryl" in payload for payload in tape.payloads)
    await engine.close()


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_05_stop_is_the_deterministic_command(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("05_stop.wav"), clock, trail_ms=800)
    await _drain(engine)
    assert tape.payloads == ["stop"], tape.transcripts
    assert tape.commands == ["!stop"]
    await engine.close()


@needs_piper
@pytest.mark.asyncio
async def test_clip_06_cough_does_not_barge(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    cascaded = await _cascaded(tmp_path, tape)
    interrupts = 0
    original = cascaded.interrupt

    async def spy() -> None:
        nonlocal interrupts
        interrupts += 1
        await original()

    cascaded.interrupt = spy  # type: ignore[method-assign]
    speak_task = asyncio.create_task(_reply_continues(cascaded))
    await asyncio.sleep(0)
    await _push(cascaded, 7, _pcm("06_cough.wav"), clock)
    spoken = await speak_task
    assert spoken == ["Hold the line.", "Then continue."]
    assert interrupts == 0
    assert tape.flushes == 0
    await cascaded.close()

    duplex_tape = _Tape()
    duplex = await _duplex(tmp_path, duplex_tape)
    duplex.note_transcript(7, "moneypenny")
    duplex._bot_speaking = True
    await _push(duplex, 7, _pcm("06_cough.wav"), clock)
    assert 0 < duplex._barge_ms < 160
    assert duplex._bot_speaking is True
    assert duplex_tape.flushes == 0
    await duplex.close()


@needs_piper
@pytest.mark.asyncio
async def test_clip_07_backchannel_does_not_stop_the_reply(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    cascaded = await _cascaded(tmp_path, tape)
    interrupts = 0
    original = cascaded.interrupt

    async def spy() -> None:
        nonlocal interrupts
        interrupts += 1
        await original()

    cascaded.interrupt = spy  # type: ignore[method-assign]
    speak_task = asyncio.create_task(_reply_continues(cascaded))
    await asyncio.sleep(0)
    await _push(cascaded, 4, _pcm("07_backchannel.wav"), clock, trail_ms=800)
    spoken = await speak_task
    assert spoken == ["Hold the line.", "Then continue."]
    assert interrupts == 0
    await cascaded.close()

    duplex = await _duplex(tmp_path, _Tape())
    duplex.note_transcript(7, "moneypenny")
    duplex._bot_speaking = True
    await _push(duplex, 4, _pcm("07_backchannel.wav"), clock)
    assert duplex._bot_speaking is True
    assert duplex._barge_ms == 0
    await duplex.close()


@needs_piper
@pytest.mark.asyncio
async def test_clip_08_hold_on_cancels_duplex_only(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    cascaded = await _cascaded(tmp_path, tape)
    interrupts = 0
    original = cascaded.interrupt

    async def spy() -> None:
        nonlocal interrupts
        interrupts += 1
        await original()

    cascaded.interrupt = spy  # type: ignore[method-assign]
    speak_task = asyncio.create_task(_reply_continues(cascaded))
    await asyncio.sleep(0)
    await _push(cascaded, 7, _pcm("08_hold_on.wav"), clock)
    spoken = await speak_task
    assert spoken == ["Hold the line.", "Then continue."]
    assert interrupts == 0
    assert tape.flushes == 0
    await cascaded.close()

    duplex_tape = _Tape()
    duplex = await _duplex(tmp_path, duplex_tape)
    duplex.note_transcript(7, "moneypenny")
    duplex._bot_speaking = True
    pcm = _pcm("08_hold_on.wav")
    cancelled = False
    for offset in range(0, len(pcm), FRAME):
        clock.advance()
        await duplex.push_rx_pcm(7, False, pcm[offset : offset + FRAME])
        if duplex_tape.flushes and not cancelled:
            assert duplex._bot_speaking is False
            assert duplex._discard_tx is True
            cancelled = True
            continue
        if cancelled:
            assert duplex._discard_tx is False
            break
    assert cancelled
    assert duplex_tape.flushes == 1
    await duplex.close()


@needs_piper
@needs_whisper
@pytest.mark.asyncio
async def test_clip_09_version_token_survives_the_sentence_splitter(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    engine = await _cascaded(tmp_path, tape)
    await _push(engine, 7, _pcm("09_jargon.wav"), clock, trail_ms=800)
    await _drain(engine)
    assert tape.payloads, f"clip 09 did not dispatch: {tape.transcripts!r}"
    transcript = " ".join(tape.transcripts)
    assert "4.1.2" in transcript, transcript
    sentences, rest = pop_complete_sentences(transcript + " ")
    pieces = [*sentences, rest]
    assert any("4.1.2" in piece for piece in pieces), pieces
    assert not any(piece.strip() in {"4", "1", "2", "1.2", "4.1"} for piece in pieces)
    await engine.close()


@needs_piper
@pytest.mark.asyncio
async def test_clip_10_hum_writes_nothing(tmp_path: Path, clock: _Clock) -> None:
    tape = _Tape()
    cascaded = await _cascaded(tmp_path, tape)
    await _push(cascaded, 7, _pcm("10_hum.wav"), clock, trail_ms=800)
    await _drain(cascaded)
    assert tape.transcripts == []
    assert tape.payloads == []
    assert tape.ducks == []
    assert tape.flushes == 0
    await cascaded.close()

    duplex_tape = _Tape()
    duplex = await _duplex(tmp_path, duplex_tape)
    duplex.note_transcript(7, "moneypenny")
    duplex._bot_speaking = True
    await _push(duplex, 7, _pcm("10_hum.wav"), clock, trail_ms=800)
    assert duplex_tape.transcripts == []
    assert duplex_tape.flushes == 0
    assert duplex._bot_speaking is True
    await duplex.close()
