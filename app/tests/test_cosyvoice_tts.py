"""CosyVoice speaks a whole sentence. Piper is only the fail-open path."""

from __future__ import annotations

import asyncio
import json

import httpx
import numpy as np
import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import (
    CascadedVoiceEngine,
    CosyVoiceClient,
    resample_24k_mono_to_48k_stereo,
)


def _ramp() -> bytes:
    samples = np.arange(0, 4000, 1000, dtype=np.int16)
    return samples.tobytes()


def test_resample_ramp_has_no_interior_plateau() -> None:
    stereo = resample_24k_mono_to_48k_stereo(_ramp())
    left = np.frombuffer(stereo, dtype="<i2")[0::2]
    right = np.frombuffer(stereo, dtype="<i2")[1::2]
    assert left.tolist() == [0, 500, 1000, 1500, 2000, 2500, 3000, 3000]
    assert right.tolist() == left.tolist()
    # The only repeated sample is the final endpoint, not a clamped chunk.
    assert left[:-1].tolist() == [0, 500, 1000, 1500, 2000, 2500, 3000]


def test_short_buffer_is_not_a_click() -> None:
    assert resample_24k_mono_to_48k_stereo(b"") == b""
    assert resample_24k_mono_to_48k_stereo(b"\x00") == b""


async def _no_utterance(_speaker: int, _text: str) -> None:
    return None


def _engine(tmp_path, client: CosyVoiceClient | None) -> CascadedVoiceEngine:
    engine = CascadedVoiceEngine(
        VoiceSettings(mode="cascaded", tts_url=""),
        MediaIpcClient(tmp_path / "media.sock"),
        _no_utterance,
    )
    engine._cosy = client
    return engine


@pytest.mark.asyncio
async def test_sentence_posts_pcm_without_a_voice_path(tmp_path) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.update(body)
        return httpx.Response(200, content=_ramp())

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        engine = _engine(tmp_path, CosyVoiceClient("http://tts.test", client=http))
        pushed: list[tuple[int, int, bytes]] = []

        async def push(uid: int, pcm: bytes, sample_rate: int = 22050, channels: int = 1) -> bool:
            del uid
            pushed.append((sample_rate, channels, pcm))
            return True

        async def end(_uid: int) -> bool:
            return True

        engine.ipc.push_voice_pcm = push  # type: ignore[method-assign]
        engine.ipc.end_voice_utterance = end  # type: ignore[method-assign]
        engine.tts.synthesize_pcm = lambda _text: (_ for _ in ()).throw(AssertionError("piper"))  # type: ignore[method-assign]

        assert await engine.speak("Hold the landing pad.") is True
        await engine.close()

    assert seen["input"] == "Hold the landing pad."
    assert seen["response_format"] == "pcm"
    assert seen["spoken_disclaimer"] is False
    assert "voice" not in seen
    assert pushed == [(48000, 2, resample_24k_mono_to_48k_stereo(_ramp()))]


@pytest.mark.asyncio
async def test_interrupt_aborts_the_request_and_skips_piper(tmp_path) -> None:
    started = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, content=_ramp())

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        engine = _engine(tmp_path, CosyVoiceClient("http://tts.test", client=http))
        piper: list[str] = []
        pushed: list[bytes] = []

        def fake_synth(sentence: str) -> tuple[bytes, int]:
            piper.append(sentence)
            return b"\x01\x00" * 8, 22050

        async def push(_uid: int, pcm: bytes, sample_rate: int = 22050, channels: int = 1) -> bool:
            del sample_rate, channels
            pushed.append(pcm)
            return True

        engine.tts._voice = object()
        engine.tts.synthesize_pcm = fake_synth  # type: ignore[method-assign]
        engine.ipc.push_voice_pcm = push  # type: ignore[method-assign]
        engine.ipc.flush_voice = lambda: _done()  # type: ignore[method-assign]

        task = asyncio.create_task(engine.speak("Hold the landing pad."))
        await asyncio.wait_for(started.wait(), timeout=1)
        await engine.interrupt()
        assert await asyncio.wait_for(task, timeout=1) is False
        await engine.close()

    assert pushed == []
    assert piper == []


async def _done() -> bool:
    return True


@pytest.mark.asyncio
async def test_http_failure_falls_open_to_piper(tmp_path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        engine = _engine(tmp_path, CosyVoiceClient("http://tts.test", client=http))
        pushed: list[tuple[int, int, bytes]] = []

        def fake_synth(_sentence: str) -> tuple[bytes, int]:
            return b"\x02\x00" * 4, 22050

        async def push(_uid: int, pcm: bytes, sample_rate: int = 22050, channels: int = 1) -> bool:
            pushed.append((sample_rate, channels, pcm))
            return True

        async def end(_uid: int) -> bool:
            return True

        engine.tts._voice = object()
        engine.tts.synthesize_pcm = fake_synth  # type: ignore[method-assign]
        engine.ipc.push_voice_pcm = push  # type: ignore[method-assign]
        engine.ipc.end_voice_utterance = end  # type: ignore[method-assign]

        assert await engine.speak("Hold the landing pad.") is True
        await engine.close()

    assert pushed == [(22050, 1, b"\x02\x00" * 4)]
