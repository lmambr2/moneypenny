"""Phase 3 tests for Hailo Whisper offload in CascadedVoiceEngine and DuplexVoiceEngine._audit_tap()."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest

from moneypenny.config import AppSettings, VoiceSettings
from moneypenny.voice import CascadedVoiceEngine, DuplexVoiceEngine, WhisperServerClient, _SpeakerBuffer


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


class _ScriptedWs:
    """One duplex socket that yields scripted frames, then ends the pump."""

    def __init__(self, messages: list[tuple[int, bytes]]) -> None:
        self._messages = list(messages)
        self.sent: list[dict[str, Any]] = []

    async def recv_message(self) -> tuple[int, bytes] | None:
        if not self._messages:
            return None
        return self._messages.pop(0)

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)


async def _drain_audit(engine: DuplexVoiceEngine, *, timeout: float = 1.0) -> None:
    pending = list(engine._audit_tasks)
    if not pending:
        return
    _done, still = await asyncio.wait(pending, timeout=timeout)
    assert not still, "audit tap task did not finish"
    await asyncio.sleep(0)


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_duplex_audit_tap_disabled_by_default() -> None:
    ipc = _FakeIpc()
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"text": "should never fire"})

    stt = WhisperServerClient("http://127.0.0.1:18095/v1/audio/transcriptions", timeout=0.5)
    await stt._client.aclose()
    stt._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    app_cfg = AppSettings(duplex_audit_tap_enabled=False, npu_enabled=True, npu_hub_url="http://127.0.0.1:18095")
    duplex = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", duplex_ws_url=""),
        ipc,  # type: ignore[arg-type]
        app_settings=app_cfg,
        audit_stt=stt,
    )
    try:
        await duplex.push_rx_pcm(7, False, _loud_pcm(0.6))
        await duplex.push_rx_pcm(7, True, b"")
        await _drain_audit(duplex)
        assert calls == 0
        assert duplex.diagnostics()["audit_tap_enabled"] is False
    finally:
        await duplex.close()
        await stt.close()


@pytest.mark.asyncio
async def test_duplex_audit_tap_scribes_transcripts_without_dispatching_tools() -> None:
    ipc = _FakeIpc()
    transcripts: list[tuple[int, str]] = []
    tool_calls: list[tuple[int, str, str]] = []
    responses = iter(
        [
            "Moneypenny, play synthwave classics",
            "Moneypenny, play",
        ]
    )

    async def on_transcript(spk: int, text: str) -> None:
        transcripts.append((spk, text))

    async def on_tool(spk: int, name: str, args: str) -> str:
        tool_calls.append((spk, name, args))
        return "ok"

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/transcriptions"
        return httpx.Response(200, json={"text": next(responses)})

    stt = WhisperServerClient("http://127.0.0.1:18095/v1/audio/transcriptions", timeout=1.0)
    await stt._client.aclose()
    stt._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    app_cfg = AppSettings(
        duplex_audit_tap_enabled=True,
        npu_enabled=True,
        npu_hub_url="http://127.0.0.1:18095",
        npu_timeout_s=1.0,
    )
    duplex = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", duplex_ws_url=""),
        ipc,  # type: ignore[arg-type]
        on_tool_call=on_tool,
        on_transcript=on_transcript,
        app_settings=app_cfg,
        audit_stt=stt,
    )
    try:
        # Finalized RX PCM is scribed. Tool dispatch stays on the duplex socket.
        await duplex.push_rx_pcm(12, False, _loud_pcm(0.6))
        await duplex.push_rx_pcm(12, True, b"")
        await _drain_audit(duplex)

        await duplex.push_rx_pcm(12, False, _loud_pcm(0.6))
        await duplex.push_rx_pcm(12, True, b"")
        await _drain_audit(duplex)

        assert transcripts == [
            (12, "Moneypenny, play synthwave classics"),
            (12, "Moneypenny, play"),
        ]
        assert tool_calls == []
        assert duplex.diagnostics()["audit_tap_enabled"] is True
    finally:
        await duplex.close()
        await stt.close()


@pytest.mark.asyncio
async def test_duplex_audit_tap_survives_hailo_outage_without_blocking_barge_in() -> None:
    ipc = _FakeIpc()
    transcripts: list[tuple[int, str]] = []
    tool_calls: list[tuple[int, str, str]] = []

    async def on_transcript(spk: int, text: str) -> None:
        transcripts.append((spk, text))

    async def on_tool(spk: int, name: str, args: str) -> str:
        tool_calls.append((spk, name, args))
        return "ok"

    # Simulate a hung Hailo NPU endpoint that stalls longer than npu_timeout_s
    async def hanging_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2.0)
        return httpx.Response(200, json={"text": "too late"})

    stt = WhisperServerClient("http://127.0.0.1:18095/v1/audio/transcriptions", timeout=0.05)
    await stt._client.aclose()
    stt._client = httpx.AsyncClient(transport=httpx.MockTransport(hanging_handler))

    app_cfg = AppSettings(
        duplex_audit_tap_enabled=True,
        npu_enabled=True,
        npu_hub_url="http://127.0.0.1:18095",
        npu_timeout_s=0.05,
    )
    duplex = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", duplex_ws_url=""),
        ipc,  # type: ignore[arg-type]
        on_tool_call=on_tool,
        on_transcript=on_transcript,
        app_settings=app_cfg,
        audit_stt=stt,
    )
    try:
        # Finalize RX PCM while Hailo hangs; push_rx_pcm MUST return immediately
        t0 = time.monotonic()
        await duplex.push_rx_pcm(5, False, _loud_pcm(0.6))
        await duplex.push_rx_pcm(5, True, b"")
        # The floor owner has to hold speech for 160 ms. A hung audit tap must
        # not delay that return.
        duplex.note_transcript(5, "moneypenny")
        duplex._bot_speaking = True
        await duplex.push_rx_pcm(5, False, _loud_pcm(0.2))
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        assert elapsed_ms < 200.0
        assert ipc.flushed == 1
        assert duplex._bot_speaking is False

        # The hung tap must fail open. Wait on the task, not a fixed sleep.
        await _drain_audit(duplex)
        assert not duplex._audit_tasks
        assert transcripts == []
        assert tool_calls == []

        # Now simulate httpx.ConnectError directly in _audit_tap
        class _RaisingStt:
            async def transcribe(self, _pcm: bytes) -> str:
                raise httpx.ConnectError("hailo-usb-hub unreachable")

            async def close(self) -> None:
                return None

        duplex._audit_stt = _RaisingStt()  # type: ignore[assignment]
        await duplex._audit_tap(5, _loud_pcm(0.6))
        assert transcripts == []
        assert tool_calls == []
    finally:
        await duplex.close()
        await stt.close()


@pytest.mark.asyncio
async def test_audit_tap_does_not_double_scribe_or_dispatch_with_the_socket() -> None:
    """The socket already runs tool_call and emits the user transcript.

    With the tap on, Whisper still scribes the RX PCM, but that same utterance
    must not dispatch BrainDisposer a second time or append a second AAR line.
    """
    ipc = _FakeIpc()
    transcripts: list[tuple[int, str]] = []
    tool_calls: list[tuple[int, str, str]] = []

    async def on_transcript(spk: int, text: str) -> None:
        transcripts.append((spk, text))

    async def on_tool(spk: int, name: str, args: str) -> str:
        tool_calls.append((spk, name, args))
        return "ok"

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "Moneypenny, skip this"})

    stt = WhisperServerClient("http://127.0.0.1:18095/v1/audio/transcriptions", timeout=1.0)
    await stt._client.aclose()
    stt._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    app_cfg = AppSettings(duplex_audit_tap_enabled=True, npu_enabled=True, npu_hub_url="http://127.0.0.1:18095")
    duplex = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", duplex_ws_url=""),
        ipc,  # type: ignore[arg-type]
        on_tool_call=on_tool,
        on_transcript=on_transcript,
        app_settings=app_cfg,
        audit_stt=stt,
    )
    try:
        await duplex.push_rx_pcm(12, False, _loud_pcm(0.6))
        await duplex.push_rx_pcm(12, True, b"")
        await _drain_audit(duplex)

        ws = _ScriptedWs(
            [
                (
                    0x1,
                    json.dumps({"type": "transcript", "speaker_id": 12, "text": "skip this please"}).encode(),
                ),
                (
                    0x1,
                    json.dumps(
                        {
                            "type": "tool_call",
                            "speaker_id": 12,
                            "call_id": "c1",
                            "name": "skip",
                            "args": "this",
                        }
                    ).encode(),
                ),
            ]
        )
        await duplex._ws_rx_pump(ws)

        assert transcripts == [(12, "Moneypenny, skip this")]
        assert tool_calls == [(12, "skip", "this")]
        assert ws.sent == [{"type": "tool_result", "call_id": "c1", "output": "ok"}]
    finally:
        await duplex.close()
        await stt.close()


def test_audit_flush_does_not_reset_barge_in_detector() -> None:
    ipc = _FakeIpc()
    duplex = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", duplex_ws_url=""),
        ipc,  # type: ignore[arg-type]
        app_settings=AppSettings(duplex_audit_tap_enabled=True),
    )
    kept = (object(), object())
    duplex.vad._last_decision[5] = True
    duplex.vad._states[5] = kept  # type: ignore[assignment]
    buf = _SpeakerBuffer()
    buf.in_speech = True
    buf.pcm.extend(_loud_pcm(0.1))
    duplex._schedule_audit_tap(5, buf)
    assert duplex.vad._last_decision.get(5) is True
    assert duplex.vad._states.get(5) is kept


def test_duplex_audit_tap_resolves_hailo_hub_url_when_npu_enabled() -> None:
    ipc: Any = _FakeIpc()
    enabled_cfg = AppSettings(
        npu_enabled=True,
        npu_hub_url="http://127.0.0.1:18095/",
        duplex_audit_tap_enabled=True,
    )
    duplex_npu = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", whisper_url="http://127.0.0.1:9000", duplex_ws_url=""),
        ipc,
        app_settings=enabled_cfg,
    )
    assert duplex_npu._resolve_audit_stt_url() == "http://127.0.0.1:18095/v1/audio/transcriptions"

    disabled_cfg = AppSettings(
        npu_enabled=False,
        npu_hub_url="http://127.0.0.1:18095",
        duplex_audit_tap_enabled=True,
    )
    duplex_legacy = DuplexVoiceEngine(
        VoiceSettings(mode="duplex", whisper_url="http://127.0.0.1:9000", duplex_ws_url=""),
        ipc,
        app_settings=disabled_cfg,
    )
    assert duplex_legacy._resolve_audit_stt_url() == "http://127.0.0.1:9000"
