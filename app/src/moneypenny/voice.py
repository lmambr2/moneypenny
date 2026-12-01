"""Pluggable VoiceEngine: Cascaded (ONNX Silero VAD + GPU whisper-server + in-process PiperVoice)
and future model-agnostic Full-Duplex S2S hook over the same bidirectional PCM interface.

Preserves all AGENTS.md voice invariants:
- Never hard-pause music on wake — duck Rust Mixer Bus A smoothly instead.
- Strict command-shape & bare-`play` rejection guards; zero STT word-alias tables.
- Zero cold-spawn subprocesses: `PiperVoice` stays resident in-process (~30 ms/sentence)
  and `whisper-server` stays resident on the AMD GPU via Podman Quadlet.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import math
import re
import struct
import time
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient

log = logging.getLogger(__name__)

# Transport verbs allowed after wake word — bare "play" without a title is explicitly rejected.
_SAFE_VOICE_COMMANDS: dict[str, str] = {
    "skip": "!skip",
    "next": "!skip",
    "stop": "!stop",
    "pause": "!pause",
    "resume": "!resume",
    "continue": "!resume",
    "queue": "!queue",
    "status": "!status",
    "follow": "!follow",
    "follow me": "!follow",
    "radio on": "!radio on",
    "radio off": "!radio off",
}

_PUNCT_RE = re.compile(r"[^\w\s'-]+")


def normalize_transcript(text: str) -> str:
    cleaned = _PUNCT_RE.sub(" ", text.lower())
    return " ".join(cleaned.split())


def extract_wake_payload(transcript: str, wake_words: list[str]) -> str | None:
    """Return the post-wake-word utterance if a wake word is present, else None."""
    norm = normalize_transcript(transcript)
    if not norm:
        return None
    for wake in sorted((w.lower().strip() for w in wake_words if w.strip()), key=len, reverse=True):
        idx = norm.find(wake)
        if idx != -1:
            # Ensure word boundary around wake word
            before_ok = idx == 0 or norm[idx - 1] == " "
            end = idx + len(wake)
            after_ok = end == len(norm) or norm[end] == " "
            if before_ok and after_ok:
                return norm[end:].strip()
    return None


def voice_command_shape_ok(payload: str) -> tuple[bool, str | None]:
    """Guard against voice false positives (bare `play`, single-word noise, etc.).

    Returns `(accepted, deterministic_command_or_none)`:
    - `(False, None)` -> ignore as noise / false positive
    - `(True, "!cmd ...")` -> deterministic command ready for CommandRouter
    - `(True, None)` -> conversational query for `!ask`
    """
    p = normalize_transcript(payload)
    if not p or len(p) < 2:
        return False, None

    if p in _SAFE_VOICE_COMMANDS:
        return True, _SAFE_VOICE_COMMANDS[p]

    # Bare "play" without a title is rejected (AGENTS.md §4).
    if p == "play" or p == "add":
        return False, None

    if p.startswith("play "):
        arg = p[5:].strip()
        if len(arg) < 2:
            return False, None
        return True, f"!play {arg}"

    if p.startswith("volume "):
        val = p[7:].strip().rstrip("%")
        if val.isdigit():
            return True, f"!vol {val}"
        return False, None

    # Conversational query must have at least 2 words to avoid stray chatter triggers.
    if len(p.split()) >= 2:
        return True, None
    return False, None


def pcm16_to_wav_bytes(pcm_16k: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_16k)
    return buf.getvalue()


class SpeechDetector:
    """In-process ONNX Silero VAD with transparent RMS energy fallback."""

    def __init__(self, model_path: str, threshold: float = 0.5) -> None:
        self.threshold = threshold
        self._session: Any = None
        self._states: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        p = Path(model_path)
        if model_path and p.is_file():
            try:
                import onnxruntime as ort  # type: ignore[import-untyped]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                self._session = ort.InferenceSession(str(p), sess_options=opts, providers=["CPUExecutionProvider"])
                log.info("Loaded Silero VAD ONNX model from %s", p)
            except Exception as exc:
                log.warning("Silero VAD unavailable (%s) — using RMS energy VAD", exc)

    def is_speech(self, speaker_id: int, pcm_16k: bytes) -> bool:
        if not pcm_16k or len(pcm_16k) < 2:
            return False
        samples = np.frombuffer(pcm_16k, dtype=np.int16)
        if samples.size == 0:
            return False

        if self._session is not None and samples.size >= 512:
            try:
                return self._run_silero(speaker_id, samples[:512])
            except Exception as exc:
                log.debug("Silero VAD inference error, falling back to RMS: %s", exc)

        # Clean calibrated RMS energy fallback (500 on int16 scale matches v1 SilenceSegmenter)
        rms = math.sqrt(float(np.mean(samples.astype(np.float32) ** 2)))
        return rms >= 500.0

    def _run_silero(self, speaker_id: int, chunk_512: np.ndarray) -> bool:
        x = (chunk_512.astype(np.float32) / 32768.0)[None, :]
        state = self._states.get(speaker_id)
        if state is None:
            state = (np.zeros((2, 1, 64), dtype=np.float32), np.zeros((2, 1, 64), dtype=np.float32))
        h, c = state
        sr = np.array([16000], dtype=np.int64)
        inputs = {inp.name for inp in self._session.get_inputs()}
        if "state" in inputs:
            # Silero v5 single state tensor (2, 1, 128)
            st = np.concatenate([h, c], axis=2)
            out, new_st = self._session.run(None, {"input": x, "state": st, "sr": sr})
            self._states[speaker_id] = (new_st[:, :, :64], new_st[:, :, 64:])
        else:
            out, hn, cn = self._session.run(None, {"input": x, "h": h, "c": c, "sr": sr})
            self._states[speaker_id] = (hn, cn)
        prob = float(out[0][0])
        return prob >= self.threshold

    def reset_speaker(self, speaker_id: int) -> None:
        self._states.pop(speaker_id, None)


class ResidentPiperTts:
    """In-process resident PiperVoice synthesizer (~30 ms/sentence, zero subprocesses)."""

    def __init__(self, model_path: str) -> None:
        self.model_path = model_path
        self._voice: Any = None
        self.sample_rate: int = 22050
        self._load()

    def _load(self) -> None:
        p = Path(self.model_path)
        if not self.model_path or not p.is_file():
            return
        try:
            from piper.voice import PiperVoice  # type: ignore[import-untyped]

            self._voice = PiperVoice.load(str(p))
            self.sample_rate = int(getattr(self._voice.config, "sample_rate", 22050))
            log.info("Loaded resident PiperVoice %s (%d Hz)", p.name, self.sample_rate)
        except Exception as exc:
            log.warning("Resident PiperVoice unavailable (%s)", exc)

    @property
    def loaded(self) -> bool:
        return self._voice is not None

    def synthesize_pcm(self, text: str) -> tuple[bytes, int]:
        """Synthesize text into raw mono s16le PCM bytes and sample rate."""
        if self._voice is None or not text.strip():
            return b"", self.sample_rate
        chunks = list(self._voice.synthesize_stream_raw(text.strip()))
        return b"".join(chunks), self.sample_rate


class WhisperServerClient:
    """Persistent HTTP client for resident GPU `whisper-server` (`/inference`)."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=15.0)

    async def transcribe(self, pcm_16k: bytes) -> str:
        if not pcm_16k or not self.base_url:
            return ""
        wav_bytes = pcm16_to_wav_bytes(pcm_16k, 16000)
        try:
            res = await self._client.post(
                f"{self.base_url}/inference",
                files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
                data={"response_format": "json", "temperature": "0.0"},
            )
            if res.status_code != 200:
                log.warning("whisper-server status=%d", res.status_code)
                return ""
            data = res.json()
            return str(data.get("text") or "").strip()
        except Exception as exc:
            log.warning("whisper-server request failed: %s", exc)
            return ""

    async def health(self) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "url": ""}
        try:
            res = await self._client.get(f"{self.base_url}/health", timeout=3.0)
            return {"ok": res.status_code == 200, "status": res.status_code, "url": self.base_url}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": self.base_url}

    async def close(self) -> None:
        await self._client.aclose()


class VoiceEngine(Protocol):
    settings: VoiceSettings

    async def push_rx_pcm(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        raise NotImplementedError

    async def speak(self, text: str) -> bool:
        raise NotImplementedError

    async def interrupt(self) -> None:
        raise NotImplementedError

    def diagnostics(self) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError


@dataclass
class _SpeakerBuffer:
    pcm: bytearray = field(default_factory=bytearray)
    in_speech: bool = False
    last_speech_ms: float = 0.0
    started_ms: float = 0.0


UtteranceHandler = Callable[[int, str], Awaitable[str | None]]


class CascadedVoiceEngine:
    """Day-1 VoiceEngine: per-speaker Silero VAD -> GPU whisper-server -> handler -> PiperVoice Bus B."""

    def __init__(
        self,
        settings: VoiceSettings,
        ipc: MediaIpcClient,
        on_utterance: UtteranceHandler,
    ) -> None:
        self.settings = settings
        self.ipc = ipc
        self.on_utterance = on_utterance
        self.vad = SpeechDetector(settings.silero_vad_path, settings.vad_threshold)
        self.stt = WhisperServerClient(settings.whisper_url)
        self.tts = ResidentPiperTts(settings.piper_model_path)
        self._buffers: dict[int, _SpeakerBuffer] = {}
        self._max_utterance_bytes = 16000 * 2 * 12  # 12 seconds max

    async def push_rx_pcm(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        if self.settings.mode != "cascaded":
            return
        now_ms = time.monotonic() * 1000.0
        buf = self._buffers.setdefault(speaker_id, _SpeakerBuffer())

        if dtx:
            if buf.in_speech and len(buf.pcm) >= 16000:  # >= 0.5 s
                await self._flush_speaker(speaker_id, buf)
            return

        speaking = self.vad.is_speech(speaker_id, pcm_16k)
        if speaking:
            if not buf.in_speech:
                buf.in_speech = True
                buf.started_ms = now_ms
            buf.last_speech_ms = now_ms
            buf.pcm.extend(pcm_16k)
            if len(buf.pcm) >= self._max_utterance_bytes:
                await self._flush_speaker(speaker_id, buf)
        elif buf.in_speech:
            buf.pcm.extend(pcm_16k)
            if (now_ms - buf.last_speech_ms) >= self.settings.silence_ms:
                await self._flush_speaker(speaker_id, buf)

    async def _flush_speaker(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.in_speech = False
        self.vad.reset_speaker(speaker_id)
        if len(audio) < 6400:  # < 200 ms
            return

        await self.ipc.set_duck(True, self.settings.duck_volume)
        try:
            transcript = await self.stt.transcribe(audio)
            if not transcript:
                return
            payload = extract_wake_payload(transcript, self.settings.wake_words)
            if payload is None:
                return
            reply = await self.on_utterance(speaker_id, payload)
            if reply and self.settings.reply_in_voice:
                await self.speak(reply)
        finally:
            await self.ipc.set_duck(False)

    async def speak(self, text: str) -> bool:
        if not text.strip():
            return False
        if not self.tts.loaded:
            return False
        # Split into sentences so first audio plays in ~30 ms without waiting for whole paragraph.
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
        utterance_id = self.ipc.next_utterance_id()
        sent_any = False
        for sentence in sentences:
            pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, sentence)
            if pcm:
                await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
                sent_any = True
        if sent_any:
            await self.ipc.end_voice_utterance(utterance_id)
        return sent_any

    async def interrupt(self) -> None:
        await self.ipc.flush_voice()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.settings.mode,
            "engine": "cascaded",
            "silero_onnx_loaded": self.vad._session is not None,
            "piper_loaded": self.tts.loaded,
            "piper_sample_rate": self.tts.sample_rate,
            "whisper_url": self.settings.whisper_url,
            "wake_words": self.settings.wake_words,
        }

    async def close(self) -> None:
        await self.stt.close()


class DuplexVoiceEngine:
    """Model-agnostic Full-Duplex S2S hook (ready for future AMD-compatible S2S engine).

    Streams 16 kHz RX PCM frames out to `duplex_ws_url` and pipes returned PCM straight
    into Rust Mixer Bus B with instant barge-in `flush_voice()`.
    """

    def __init__(self, settings: VoiceSettings, ipc: MediaIpcClient) -> None:
        self.settings = settings
        self.ipc = ipc
        self._active_utterance: int = 0
        self._rx_queue: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=256)

    async def push_rx_pcm(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        if self.settings.mode != "duplex" or dtx or not pcm_16k:
            return
        with contextlib.suppress(asyncio.QueueFull):
            self._rx_queue.put_nowait((speaker_id, pcm_16k))

    async def push_duplex_tx_pcm(self, pcm: bytes, *, sample_rate: int = 24000, channels: int = 1) -> None:
        if self._active_utterance == 0:
            self._active_utterance = self.ipc.next_utterance_id()
        await self.ipc.push_voice_pcm(self._active_utterance, pcm, sample_rate=sample_rate, channels=channels)

    async def speak(self, text: str) -> bool:
        # In duplex mode, out-of-band text prompts are ignored unless bridged by S2S control.
        _ = text
        return False

    async def interrupt(self) -> None:
        self._active_utterance = 0
        await self.ipc.flush_voice()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.settings.mode,
            "engine": "duplex",
            "duplex_ws_url": self.settings.duplex_ws_url,
            "queued_rx_frames": self._rx_queue.qsize(),
        }

    async def close(self) -> None:
        await self.interrupt()


def make_voice_frame_header(utterance_id: int, channels: int, sample_rate: int) -> bytes:
    return struct.pack(">IBI", utterance_id, channels, sample_rate)
