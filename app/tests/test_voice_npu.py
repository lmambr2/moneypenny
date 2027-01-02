"""Phase 3 tests for Hailo Whisper offload in CascadedVoiceEngine."""

from __future__ import annotations

import asyncio

import httpx

from moneypenny.config import VoiceSettings
from moneypenny.voice import CascadedVoiceEngine, WhisperServerClient


class _FakeIpc:
    def __init__(self) -> None:
        self.flushed = 0
        self.ducks: list[tuple[bool, float | None]] = []
        self._utt = 0

    def next_utterance_id(self) -> int:
        self._utt += 1
        return self._utt

    async def set_duck(self, active: bool, volume: float | None = None) -> None:
        self.ducks.append((active, volume))

    async def flush_voice(self) -> None:
        self.flushed += 1

    async def push_voice_pcm(
        self,
        utterance_id: int,
        pcm: bytes,
        *,
        sample_rate: int = 24000,
        channels: int = 1,
    ) -> None:
        pass

    async def end_voice_utterance(self, utterance_id: int) -> None:
        pass


def _loud_pcm(duration_s: float = 0.6, sample_rate: int = 16000) -> bytes:
    """Return loud int16 PCM (~8192 amplitude, well above RMS VAD threshold 500)."""
    sample_count = int(duration_s * sample_rate)
    return b"\x00\x20" * sample_count


async def test_cascaded_whisper_client_targets_hailo_transcriptions() -> None:
    ipc = _FakeIpc()
    seen_paths: list[str] = []

    async def hailo_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "Moneypenny skip"})
        return httpx.Response(404)

    sample_pcm = _loud_pcm(0.25)

    for hub_url in (
        "http://127.0.0.1:18095/v1/audio/transcriptions",
        "http://127.0.0.1:18095/v1",
        "http://127.0.0.1:18095",
    ):
        seen_paths.clear()
        engine = CascadedVoiceEngine(
            VoiceSettings(mode="cascaded", whisper_url=hub_url, whisper_model="hailo-whisper-tiny"),
            ipc,  # type: ignore[arg-type]
            lambda _spk, _payload: asyncio.sleep(0),
        )
        await engine.stt._client.aclose()
        engine.stt._client = httpx.AsyncClient(transport=httpx.MockTransport(hailo_handler))
        try:
            assert await engine.stt.transcribe(sample_pcm) == "Moneypenny skip"
            assert "/v1/audio/transcriptions" in seen_paths
        finally:
            await engine.close()

    # Non-dict JSON fails open cleanly
    async def malformed_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["not", "a", "dict"])

    client = WhisperServerClient("http://127.0.0.1:18095/v1/audio/transcriptions", timeout=0.5)
    await client._client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(malformed_handler))
    try:
        assert await client.transcribe(sample_pcm) == ""
    finally:
        await client.close()
