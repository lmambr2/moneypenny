"""Pluggable VoiceEngine: Cascaded (ONNX Silero VAD + GPU whisper-server + in-process PiperVoice)
and Local AMD Full-Duplex S2S WebSocket engine over the same bidirectional UDS PCM interface.

Preserves all AGENTS.md voice invariants:
- Never hard-pause music on wake — duck Rust Mixer Bus A smoothly instead.
- Strict command-shape & bare-`play` rejection guards; operator-defined `user_aliases` only.
- Zero cold-spawn subprocesses: `PiperVoice` stays resident in-process (~30 ms/sentence)
  and `whisper-server` stays resident on the AMD GPU via Podman Quadlet.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import ssl
import struct
import time
import wave
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
import numpy as np

from moneypenny.config import AppSettings, VoiceSettings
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
_SENTENCE_BOUNDARY_RE = re.compile(r"([.!?;:\n])\s+")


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
            before_ok = idx == 0 or norm[idx - 1] == " "
            end = idx + len(wake)
            after_ok = end == len(norm) or norm[end] == " "
            if before_ok and after_ok:
                return norm[end:].strip()
    return None


def voice_command_shape_ok(
    payload: str,
    user_aliases: dict[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Guard against voice false positives (bare `play`, single-word noise, etc.).

    Returns `(accepted, deterministic_command_or_none)`:
    - `(False, None)` -> ignore as noise / false positive
    - `(True, "!cmd ...")` -> deterministic command ready for CommandRouter
    - `(True, None)` -> conversational query for `!ask`
    """
    p = normalize_transcript(payload)
    if not p or len(p) < 2:
        return False, None

    # Bare "play" / "add" without a title is ALWAYS rejected.
    if p in ("play", "add"):
        return False, None

    if user_aliases:
        for phrase, target_cmd in user_aliases.items():
            norm_phrase = normalize_transcript(phrase)
            if norm_phrase and p == norm_phrase and target_cmd.strip():
                cmd = target_cmd.strip()
                return True, cmd if cmd.startswith("!") else f"!{cmd}"

    if p in _SAFE_VOICE_COMMANDS:
        return True, _SAFE_VOICE_COMMANDS[p]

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


def pop_complete_sentences(buf: str) -> tuple[list[str], str]:
    """Extract ready-to-speak sentences (`>= 12` chars) from an incremental token buffer (`O1`)."""
    sentences: list[str] = []
    while True:
        found_split = -1
        for m in _SENTENCE_BOUNDARY_RE.finditer(buf):
            if m.end() >= 12:
                found_split = m.end()
                break
        if found_split == -1:
            break
        chunk = buf[:found_split].strip()
        buf = buf[found_split:]
        if chunk:
            sentences.append(chunk)
    return sentences, buf


def pcm16_to_wav_bytes(pcm_16k: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_16k)
    return buf.getvalue()


# Silero's exported 16 kHz graph reads 64 samples of prior audio ahead of each
# 512-sample window. The window of new audio stays 512.
_SILERO_CONTEXT = 64


class SpeechDetector:
    """In-process ONNX Silero VAD with per-speaker 512-sample rolling accumulator (`B3`) & RMS fallback."""

    def __init__(self, model_path: str, threshold: float = 0.5) -> None:
        self.threshold = threshold
        self._session: Any = None
        self._states: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._sample_accum: dict[int, np.ndarray] = {}
        self._last_decision: dict[int, bool] = {}
        self._context: dict[int, np.ndarray] = {}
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

        if self._session is not None:
            try:
                prev = self._sample_accum.get(speaker_id)
                accum = samples.copy() if prev is None or prev.size == 0 else np.concatenate((prev, samples))
                any_window_speech = False
                ran_window = False
                while accum.size >= 512:
                    ran_window = True
                    if self._run_silero(speaker_id, accum[:512]):
                        any_window_speech = True
                    accum = accum[512:]
                self._sample_accum[speaker_id] = accum
                if ran_window:
                    self._last_decision[speaker_id] = any_window_speech
                    return any_window_speech
                if speaker_id in self._last_decision:
                    return self._last_decision[speaker_id]
                # A 20 ms frame is shorter than Silero's window. Do not call it
                # speech or silence from RMS until a real window has run.
                return False
            except Exception as exc:
                log.debug("Silero VAD inference error, falling back to RMS: %s", exc)

        # Calibrated RMS energy fallback (500 on int16 scale)
        rms = math.sqrt(float(np.mean(samples.astype(np.float32) ** 2)))
        return rms >= 500.0

    def _run_silero(self, speaker_id: int, chunk_512: np.ndarray) -> bool:
        audio = chunk_512.astype(np.float32) / 32768.0
        ctx = self._context.get(speaker_id)
        if ctx is None or ctx.shape != (_SILERO_CONTEXT,):
            ctx = np.zeros(_SILERO_CONTEXT, dtype=np.float32)
        window = np.concatenate((ctx, audio))
        x = window[None, :]
        state = self._states.get(speaker_id)
        if state is None:
            state = (np.zeros((2, 1, 64), dtype=np.float32), np.zeros((2, 1, 64), dtype=np.float32))
        h, c = state
        sr = np.array(16000, dtype=np.int64)
        inputs = {inp.name for inp in self._session.get_inputs()}
        if "state" in inputs:
            st = np.concatenate([h, c], axis=2)
            out, new_st = self._session.run(None, {"input": x, "state": st, "sr": sr})
            self._states[speaker_id] = (new_st[:, :, :64], new_st[:, :, 64:])
        else:
            out, hn, cn = self._session.run(None, {"input": x, "h": h, "c": c, "sr": sr})
            self._states[speaker_id] = (hn, cn)
        self._context[speaker_id] = window[-_SILERO_CONTEXT:].copy()
        prob = float(out[0][0])
        return prob >= self.threshold

    def reset_speaker(self, speaker_id: int) -> None:
        self._states.pop(speaker_id, None)
        self._sample_accum.pop(speaker_id, None)
        self._last_decision.pop(speaker_id, None)
        self._context.pop(speaker_id, None)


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
    """Persistent HTTP client supporting `whisper.cpp` (`/inference`) & OpenAI `/v1/audio/transcriptions`."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self.api_key = api_key.strip()
        self.timeout = float(timeout)
        self._resolved_mode: str | None = None
        self._client = httpx.AsyncClient(timeout=self.timeout)

    def _headers(self) -> dict[str, str]:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    def _endpoint_for_mode(self, mode: str) -> str:
        if mode == "openai":
            if self.base_url.endswith("/audio/transcriptions"):
                return self.base_url
            if self.base_url.endswith("/v1"):
                return f"{self.base_url}/audio/transcriptions"
            if self.base_url.endswith("/inference"):
                return f"{self.base_url[: -len('/inference')]}/v1/audio/transcriptions"
            return f"{self.base_url}/v1/audio/transcriptions"
        if mode == "pcm_asr":
            if self.base_url.endswith("/asr"):
                return self.base_url
            return f"{self.base_url}/asr"
        if self.base_url.endswith("/inference"):
            return self.base_url
        return f"{self.base_url}/inference"

    def _initial_mode(self) -> str:
        if self._resolved_mode is not None:
            return self._resolved_mode
        if self.base_url.endswith(("/v1", "/v1/audio/transcriptions", "/audio/transcriptions")):
            return "openai"
        if self.base_url.endswith("/inference"):
            return "whisper_cpp"
        return "auto"

    async def _post_mode(self, mode: str, wav_bytes: bytes, pcm_16k: bytes = b"") -> httpx.Response:
        url = self._endpoint_for_mode(mode)
        if mode == "pcm_asr":
            headers = self._headers()
            headers["X-Sample-Rate"] = "16000"
            headers["X-Channels"] = "1"
            headers["Content-Type"] = "application/octet-stream"
            return await self._client.post(url, headers=headers, content=pcm_16k)
        data: dict[str, str] = {"response_format": "json", "temperature": "0.0"}
        if mode == "openai":
            data["model"] = self.model or "whisper-1"
        return await self._client.post(
            url,
            headers=self._headers(),
            files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
            data=data,
        )

    async def transcribe(self, pcm_16k: bytes) -> str:
        if not pcm_16k or not self.base_url:
            return ""
        wav_bytes = pcm16_to_wav_bytes(pcm_16k, 16000)
        mode = self._initial_mode()
        try:
            if mode == "auto":
                res = await self._post_mode("whisper_cpp", wav_bytes)
                if res.status_code in (404, 405):
                    res = await self._post_mode("openai", wav_bytes)
                    if res.status_code in (404, 405):
                        res = await self._post_mode("pcm_asr", wav_bytes, pcm_16k)
                        if res.status_code == 200:
                            self._resolved_mode = "pcm_asr"
                    elif res.status_code == 200:
                        self._resolved_mode = "openai"
                elif res.status_code == 200:
                    self._resolved_mode = "whisper_cpp"
            else:
                res = await self._post_mode(mode, wav_bytes, pcm_16k)
            if res.status_code != 200:
                log.warning("STT status=%d from %s", res.status_code, self.base_url)
                return ""
            data = res.json()
            if not isinstance(data, dict):
                return ""
            return str(data.get("text") or "").strip()
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            log.warning("STT request failed: %s", exc)
            return ""
        except Exception as exc:
            log.warning("STT response parse failed: %s", exc)
            return ""

    async def health(self) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "url": ""}
        origin = self.base_url
        for suffix in ("/v1/audio/transcriptions", "/audio/transcriptions", "/inference", "/v1"):
            if origin.endswith(suffix):
                origin = origin[: -len(suffix)]
                break
        v1_url = self.base_url if self.base_url.endswith("/v1") else f"{origin}/v1"
        headers = self._headers()
        try:
            res = await self._client.get(f"{origin}/health", headers=headers, timeout=3.0)
            if res.status_code == 200:
                return {"ok": True, "status": 200, "url": self.base_url}
            res2 = await self._client.get(f"{v1_url}/models", headers=headers, timeout=3.0)
            return {"ok": res2.status_code == 200, "status": res2.status_code, "url": self.base_url}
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

    async def speak_stream(self, token_stream: AsyncIterator[str]) -> str:
        raise NotImplementedError

    async def interrupt(self) -> None:
        raise NotImplementedError

    def diagnostics(self) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError


_PREROLL_FRAMES = 4
_BARGE_IN_MS = 160.0
_STT_INFLIGHT = 2
_STT_PENDING = 8


@dataclass
class _SpeakerBuffer:
    pcm: bytearray = field(default_factory=bytearray)
    in_speech: bool = False
    last_speech_ms: float = 0.0
    started_ms: float = 0.0
    preroll: deque[bytes] = field(default_factory=lambda: deque(maxlen=_PREROLL_FRAMES))


def _note_rx_frame(buf: _SpeakerBuffer, speaking: bool, pcm: bytes, now_ms: float) -> None:
    """Keep up to 80 ms of audio from before the speech edge, then the utterance."""
    if speaking:
        if not buf.in_speech:
            buf.in_speech = True
            buf.started_ms = now_ms
            for prior in buf.preroll:
                buf.pcm.extend(prior)
            buf.preroll.clear()
        buf.last_speech_ms = now_ms
        buf.pcm.extend(pcm)
    elif buf.in_speech:
        buf.pcm.extend(pcm)
    else:
        buf.preroll.append(pcm)


def _drop_oldest_tasks(tasks: set[asyncio.Task[None]], limit: int) -> None:
    """Keep the pending set bounded. Cancel the oldest without waiting on it."""
    while len(tasks) >= limit:
        oldest = next(iter(tasks))
        oldest.cancel()
        tasks.discard(oldest)


UtteranceHandler = Callable[[int, str], Awaitable[str | None]]
TranscriptTap = Callable[[int, str], Awaitable[None]]
DuplexToolHandler = Callable[[int, str, str], Awaitable[str]]
SidecarHandler = Callable[[int, str, str | None], Awaitable[str | None]]


class CascadedVoiceEngine:
    """Per-speaker Silero VAD -> GPU whisper-server -> handler -> streaming PiperVoice Bus B."""

    def __init__(
        self,
        settings: VoiceSettings,
        ipc: MediaIpcClient,
        on_utterance: UtteranceHandler,
        *,
        on_transcript: TranscriptTap | None = None,
        stt_api_key: str = "",
    ) -> None:
        self.settings = settings
        self.ipc = ipc
        self.on_utterance = on_utterance
        self.on_transcript = on_transcript
        self.vad = SpeechDetector(settings.silero_vad_path, settings.vad_threshold)
        self.stt = WhisperServerClient(
            settings.whisper_url,
            model=settings.whisper_model,
            api_key=stt_api_key,
        )
        self.tts = ResidentPiperTts(settings.piper_model_path)
        self._buffers: dict[int, _SpeakerBuffer] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._speak_gen = 0
        self._stt_slots = asyncio.Semaphore(_STT_INFLIGHT)

    def _max_utterance_bytes(self) -> int:
        return int(max(5.0, float(self.settings.max_utterance_sec)) * 16000 * 2)

    async def push_rx_pcm(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        if self.settings.mode != "cascaded":
            return
        now_ms = time.monotonic() * 1000.0
        buf = self._buffers.setdefault(speaker_id, _SpeakerBuffer())

        if dtx:
            if buf.in_speech and len(buf.pcm) >= 16000:  # >= 0.5 s
                self._schedule_flush(speaker_id, buf)
            return

        speaking = self.vad.is_speech(speaker_id, pcm_16k)
        _note_rx_frame(buf, speaking, pcm_16k, now_ms)
        over_cap = speaking and len(buf.pcm) >= self._max_utterance_bytes()
        trailed_off = (
            buf.in_speech
            and not speaking
            and (now_ms - buf.last_speech_ms) >= self.settings.silence_ms
        )
        if over_cap or trailed_off:
            self._schedule_flush(speaker_id, buf)

    def _schedule_flush(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.preroll.clear()
        buf.in_speech = False
        self.vad.reset_speaker(speaker_id)
        if len(audio) < 6400:  # < 200 ms
            return
        _drop_oldest_tasks(self._tasks, _STT_PENDING)
        task = asyncio.create_task(self._process_utterance(speaker_id, audio))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process_utterance(self, speaker_id: int, audio: bytes) -> None:
        async with self._stt_slots:
            transcript = await self.stt.transcribe(audio)
        if not transcript:
            return
        if self.on_transcript is not None:
            with contextlib.suppress(Exception):
                await self.on_transcript(speaker_id, transcript)

        payload = extract_wake_payload(transcript, self.settings.wake_words)
        if not payload:
            return

        await self.ipc.set_duck(True, self.settings.duck_volume)
        try:
            reply = await self.on_utterance(speaker_id, payload)
            if reply and self.settings.reply_in_voice:
                await self.speak(reply)
        finally:
            await self.ipc.set_duck(False)

    async def speak(self, text: str) -> bool:
        if not text.strip() or not self.tts.loaded:
            return False
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
        generation = self._speak_gen
        utterance_id = self.ipc.next_utterance_id()
        sent_any = False
        for sentence in sentences:
            if generation != self._speak_gen:
                break
            pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, sentence)
            if not pcm or generation != self._speak_gen:
                continue
            await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
            sent_any = True
        if sent_any and generation == self._speak_gen:
            await self.ipc.end_voice_utterance(utterance_id)
        return sent_any

    async def speak_stream(self, token_stream: AsyncIterator[str]) -> str:
        """Consume an LLM SSE token stream, synthesizing each sentence immediately (`O1`)."""
        full_parts: list[str] = []
        pending = ""
        generation = self._speak_gen
        utterance_id = self.ipc.next_utterance_id()
        sent_any = False

        async for piece in token_stream:
            if generation != self._speak_gen:
                break
            full_parts.append(piece)
            if not self.settings.reply_in_voice or not self.tts.loaded:
                continue
            pending += piece
            ready, pending = pop_complete_sentences(pending)
            for sentence in ready:
                if generation != self._speak_gen:
                    break
                pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, sentence)
                if not pcm or generation != self._speak_gen:
                    continue
                await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
                sent_any = True
            if generation != self._speak_gen:
                break

        cancelled = generation != self._speak_gen
        tail = pending.strip()
        if tail and not cancelled and self.settings.reply_in_voice and self.tts.loaded:
            pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, tail)
            if pcm and generation == self._speak_gen:
                await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
                sent_any = True
        if sent_any and generation == self._speak_gen:
            await self.ipc.end_voice_utterance(utterance_id)
        if cancelled:
            closer = getattr(token_stream, "aclose", None)
            if closer is not None:
                await closer()
        return "".join(full_parts).strip()

    async def interrupt(self) -> None:
        self._speak_gen += 1
        await self.ipc.flush_voice()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.settings.mode,
            "engine": "cascaded",
            "silero_onnx_loaded": self.vad._session is not None,
            "piper_loaded": self.tts.loaded,
            "piper_sample_rate": self.tts.sample_rate,
            "whisper_url": self.settings.whisper_url,
            "whisper_model": self.settings.whisper_model,
            "max_utterance_sec": self.settings.max_utterance_sec,
            "stream_tts": self.settings.stream_tts,
            "wake_words": self.settings.wake_words,
        }

    async def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        await self.stt.close()


# ── Minimal Zero-Dependency RFC 6455 Async WebSocket Client for Duplex S2S ──


class _Rfc6455Client:
    """Lightweight async RFC 6455 WebSocket client (`ws://` / `wss://`) using stdlib `asyncio`."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self._lock = asyncio.Lock()

    @classmethod
    async def connect(cls, ws_url: str, timeout: float = 5.0) -> _Rfc6455Client:
        parsed = urlparse(ws_url.strip())
        if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
            raise ValueError(f"Invalid WebSocket URL: {ws_url!r}")
        use_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        ssl_ctx = ssl.create_default_context() if use_tls else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(parsed.hostname, port, ssl=ssl_ctx), timeout=timeout
        )
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        writer.write(req.encode("ascii"))
        await writer.drain()
        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if b"101" not in status_line:
            writer.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line.decode(errors='replace').strip()}")
        expected_accept = base64.b64encode(
            hashlib.sha1(
                (ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii"),
                usedforsecurity=False,
            ).digest()
        ).decode("ascii")
        accept_ok = False
        while True:
            hdr = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if hdr in (b"\r\n", b"\n", b""):
                break
            low = hdr.decode("latin1").strip()
            if low.lower().startswith("sec-websocket-accept:"):
                val = low.split(":", 1)[1].strip()
                accept_ok = val == expected_accept
        if not accept_ok:
            writer.close()
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")
        return cls(reader, writer)

    async def send_frame(self, opcode: int, data: bytes) -> None:
        mask_key = os.urandom(4)
        n = len(data)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack(">H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack(">Q", n))
        hdr.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        async with self._lock:
            self.writer.write(bytes(hdr) + masked)
            await self.writer.drain()

    async def send_json(self, obj: dict[str, Any]) -> None:
        await self.send_frame(0x1, json.dumps(obj).encode("utf-8"))

    async def recv_message(self) -> tuple[int, bytes] | None:
        while True:
            try:
                head = await self.reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = head[0] & 0x0F
            masked = (head[1] & 0x80) != 0
            length = head[1] & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", await self.reader.readexactly(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", await self.reader.readexactly(8))
            if length > 4 * 1024 * 1024:
                raise ValueError("Oversized WebSocket frame")
            mask_key = await self.reader.readexactly(4) if masked else b""
            payload = await self.reader.readexactly(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:  # Close
                return None
            if opcode == 0x9:  # Ping -> Pong
                await self.send_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x2):
                return opcode, payload

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.send_frame(0x8, b"")
            self.writer.close()
            await self.writer.wait_closed()


class SpeakerFrameMixer:
    """Mix the latest frame from each speaker into one frame.

    TeamSpeak delivers one 20 ms frame per person. Sending those frames one
    after another makes two people sound like twice as much audio, so the
    model falls behind. A second frame from the same person replaces the
    first, so a burst cannot pile up into lag.
    """

    def __init__(self) -> None:
        self._latest: dict[int, bytes] = {}

    def push(self, speaker_id: int, pcm: bytes) -> None:
        if len(pcm) >= 2:
            self._latest[speaker_id] = pcm[: len(pcm) // 2 * 2]

    def take(self) -> bytes | None:
        frames = list(self._latest.values())
        self._latest.clear()
        if not frames:
            return None
        if len(frames) == 1:
            return frames[0]
        decoded = [struct.unpack(f"<{len(frame) // 2}h", frame) for frame in frames]
        width = max(len(samples) for samples in decoded)
        mixed: list[int] = []
        for index in range(width):
            total = 0
            for samples in decoded:
                if index < len(samples):
                    total += samples[index]
            mixed.append(max(-32768, min(32767, total)))
        return struct.pack(f"<{width}h", *mixed)


def _load_spotter(settings: VoiceSettings):
    """Build the CPU keyword spotter, or None when it is off or cannot load."""
    model_dir = settings.kws_model_dir.strip()
    if not model_dir:
        return None
    try:
        from moneypenny.kws import SherpaWakeSpotter

        spotter = SherpaWakeSpotter(model_dir, list(settings.wake_words))
    except Exception:
        log.warning("wake spotter disabled", exc_info=True)
        return None
    log.info("wake spotter ready (%s)", model_dir)
    return spotter


class DuplexVoiceEngine:
    """Local AMD Full-Duplex S2S WebSocket Engine (`E4`).

    - Streams 16 kHz RX PCM frames to `duplex_ws_url` (`ws://127.0.0.1:8999/v1/duplex`)
    - Instant `<200 ms` natural barge-in: human speech flushes Rust Bus B & cancels S2S turn
    - Routes S2S tool-call JSON frames back through `BrainDisposer` + `RightsEvaluator`
    - Falls back to resident `PiperVoice` for out-of-band `speak()` if S2S socket is offline
    """

    def __init__(
        self,
        settings: VoiceSettings,
        ipc: MediaIpcClient,
        *,
        on_tool_call: DuplexToolHandler | None = None,
        on_transcript: TranscriptTap | None = None,
        on_sidecar: SidecarHandler | None = None,
        app_settings: AppSettings | None = None,
        audit_stt: WhisperServerClient | None = None,
        stt_api_key: str = "",
    ) -> None:
        self.settings = settings
        self.ipc = ipc
        self.on_tool_call = on_tool_call
        self.on_transcript = on_transcript
        self.on_sidecar = on_sidecar
        self.app_settings = app_settings
        self._stt_api_key = stt_api_key
        self._audit_stt: WhisperServerClient | None = audit_stt
        self._owns_audit_stt: bool = False
        self._audit_buffers: dict[int, _SpeakerBuffer] = {}
        self._audit_tasks: set[asyncio.Task[None]] = set()
        self.vad = SpeechDetector(settings.silero_vad_path, settings.vad_threshold)
        self.fallback_tts = ResidentPiperTts(settings.piper_model_path)
        self._stt = (
            WhisperServerClient(settings.whisper_url, model=settings.whisper_model, api_key=stt_api_key)
            if settings.duplex_parallel_stt
            else None
        )
        self._sidecar_buffers: dict[int, _SpeakerBuffer] = {}
        self._sidecar_tasks: set[asyncio.Task[None]] = set()
        self._lease_speaker_id: int | None = None
        self._lease_until = 0.0
        self._active_utterance: int = 0
        self._bot_speaking: bool = False
        self._discard_tx = False
        self._barge_ms = 0.0
        self._stt_slots = asyncio.Semaphore(_STT_INFLIGHT)
        self._ws_connected: bool = False
        self._ws: _Rfc6455Client | None = None
        self._stop = asyncio.Event()
        self._rx_queue: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=256)
        self._supervisor_task: asyncio.Task[None] | None = None
        self._spotter = _load_spotter(settings)

    def _is_audit_tap_enabled(self) -> bool:
        return bool(self.app_settings is not None and self.app_settings.duplex_audit_tap_enabled)

    def _resolve_audit_stt_url(self) -> str:
        if self.app_settings is not None and self.app_settings.npu_enabled:
            hub = self.app_settings.npu_hub_url.strip().rstrip("/")
            if hub:
                if hub.endswith("/v1/audio/transcriptions"):
                    return hub
                if hub.endswith("/v1"):
                    return f"{hub}/audio/transcriptions"
                return f"{hub}/v1/audio/transcriptions"
        return self.settings.whisper_url.strip()

    def _get_audit_stt(self) -> WhisperServerClient | None:
        if self._audit_stt is not None:
            return self._audit_stt
        url = self._resolve_audit_stt_url()
        if not url:
            return None
        timeout_s = float(self.app_settings.npu_timeout_s) if self.app_settings is not None else 5.0
        self._audit_stt = WhisperServerClient(
            url,
            model=self.settings.whisper_model,
            api_key=self._stt_api_key,
            timeout=timeout_s,
        )
        self._owns_audit_stt = True
        return self._audit_stt

    def _max_audit_utterance_bytes(self) -> int:
        return int(max(5.0, float(self.settings.max_utterance_sec)) * 16000 * 2)

    def _buffer_audit_pcm(self, speaker_id: int, pcm_16k: bytes, *, speaking: bool) -> None:
        now_ms = time.monotonic() * 1000.0
        buf = self._audit_buffers.setdefault(speaker_id, _SpeakerBuffer())
        if speaking:
            if not buf.in_speech:
                buf.in_speech = True
                buf.started_ms = now_ms
            buf.last_speech_ms = now_ms
            buf.pcm.extend(pcm_16k)
            if len(buf.pcm) >= self._max_audit_utterance_bytes():
                self._schedule_audit_tap(speaker_id, buf)
        elif buf.in_speech:
            buf.pcm.extend(pcm_16k)
            if (now_ms - buf.last_speech_ms) >= self.settings.silence_ms:
                self._schedule_audit_tap(speaker_id, buf)

    def _schedule_audit_tap(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.in_speech = False
        # Do not reset self.vad. Barge-in and this buffer share that detector, and
        # a max-length flush mid-utterance would clear Silero state on the next frame.
        if len(audio) < 6400:  # < 200 ms
            return
        task = asyncio.create_task(self._audit_tap(speaker_id, audio), name=f"duplex-audit-{speaker_id}")
        self._audit_tasks.add(task)
        task.add_done_callback(self._audit_tasks.discard)

    async def _audit_tap(self, speaker_id: int, pcm_16k: bytes) -> None:
        """Non-blocking finalized RX PCM tee to `WhisperServerClient`.

        Feeds `OpsScribe` AARs (`on_transcript`) only. Tool calls stay on the duplex
        socket `tool_call` path, which returns `tool_result` to the model. Dispatching
        from both paths runs `BrainDisposer` twice. Swallows `httpx.HTTPError` and
        timeouts so `<200 ms` barge-in and duplex audio streaming never stall.
        """
        if not self._is_audit_tap_enabled() or not pcm_16k:
            return
        client = self._get_audit_stt()
        if client is None:
            return
        timeout_s = float(self.app_settings.npu_timeout_s) if self.app_settings is not None else 5.0
        try:
            transcript = await asyncio.wait_for(client.transcribe(pcm_16k), timeout=timeout_s)
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            log.debug("Duplex audit tap failed open for speaker %d: %s", speaker_id, exc)
            return
        except Exception as exc:
            log.debug("Duplex audit tap skipped for speaker %d: %s", speaker_id, exc)
            return

        transcript = transcript.strip()
        if not transcript:
            return

        if self.on_transcript is not None:
            try:
                await self.on_transcript(speaker_id, transcript)
            except Exception as exc:
                log.debug("Duplex audit on_transcript error for speaker %d: %s", speaker_id, exc)

    def start(self) -> None:
        if self._supervisor_task is None or self._supervisor_task.done():
            self._stop.clear()
            self._supervisor_task = asyncio.create_task(self._duplex_supervisor(), name="duplex-s2s")

    def note_transcript(self, speaker_id: int, text: str) -> None:
        """Open the floor only when the wake word was actually said."""
        if extract_wake_payload(text, self.settings.wake_words) is None:
            return
        self._lease_speaker_id = int(speaker_id)
        self._lease_until = time.time() + max(1.0, float(self.settings.duplex_lease_sec))

    async def handle_sidecar_text(self, speaker_id: int, text: str) -> None:
        payload = extract_wake_payload(text, self.settings.wake_words)
        if payload is None or self.on_sidecar is None:
            return
        self.note_transcript(speaker_id, text)
        if not payload.strip():
            return
        accepted, det_cmd = voice_command_shape_ok(payload, self.settings.user_aliases)
        if not accepted:
            return
        try:
            reply = await self.on_sidecar(speaker_id, payload, det_cmd)
        except Exception:
            log.exception("duplex sidecar failed")
            return
        if not reply or not self._ws_connected or self._ws is None:
            return
        filler = "Right." if det_cmd else "One moment."
        with contextlib.suppress(Exception):
            await self._ws.send_json({"type": "inject_tool_answer", "text": reply, "filler": filler})

    async def _feed_sidecar(self, speaker_id: int, pcm_16k: bytes) -> None:
        if self._stt is None:
            return
        now_ms = time.monotonic() * 1000.0
        buf = self._sidecar_buffers.setdefault(speaker_id, _SpeakerBuffer())
        speaking = self.vad.is_speech(speaker_id, pcm_16k)
        _note_rx_frame(buf, speaking, pcm_16k, now_ms)
        cap = int(max(5.0, float(self.settings.max_utterance_sec)) * 16000 * 2)
        over_cap = speaking and len(buf.pcm) >= cap
        trailed_off = (
            buf.in_speech
            and not speaking
            and (now_ms - buf.last_speech_ms) >= self.settings.silence_ms
        )
        if over_cap or trailed_off:
            self._schedule_sidecar(speaker_id, buf)

    def _schedule_sidecar(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.preroll.clear()
        buf.in_speech = False
        self.vad.reset_speaker(speaker_id)
        if len(audio) < 6400:
            return
        _drop_oldest_tasks(self._sidecar_tasks, _STT_PENDING)
        task = asyncio.create_task(self._process_sidecar(speaker_id, audio))
        self._sidecar_tasks.add(task)
        task.add_done_callback(self._sidecar_tasks.discard)

    async def _process_sidecar(self, speaker_id: int, audio: bytes) -> None:
        if self._stt is None:
            return
        async with self._stt_slots:
            transcript = await self._stt.transcribe(audio)
        if transcript:
            await self.handle_sidecar_text(speaker_id, transcript)

    async def _send_idle_silence(self) -> None:
        if not self._ws_connected or self._ws is None:
            return
        with contextlib.suppress(Exception):
            await self._ws.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "sample_rate": 16000,
                    "audio": base64.b64encode(b"\x00\x00" * 320).decode("ascii"),
                }
            )

    def _note_spotter(self, speaker_id: int, pcm_16k: bytes) -> None:
        spotter = getattr(self, "_spotter", None)
        if spotter is None:
            return
        hit = spotter.feed(speaker_id, pcm_16k)
        if hit:
            self.note_transcript(speaker_id, hit)

    async def push_rx_pcm(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        if self.settings.mode != "duplex":
            return
        # Silence still advances the keyword spotter. The name is often followed
        # by a pause, and the spotter needs those frames before it will fire.
        # The pause itself is not speech, so it is not forwarded.
        if dtx or not pcm_16k:
            self._note_spotter(speaker_id, pcm_16k)
            if dtx and self._is_audit_tap_enabled():
                buf = self._audit_buffers.get(speaker_id)
                if buf is not None and buf.in_speech and len(buf.pcm) >= 16000:
                    self._schedule_audit_tap(speaker_id, buf)
            return
        if self._supervisor_task is None:
            self.start()
        if self.settings.duplex_parallel_stt:
            await self._feed_sidecar(speaker_id, pcm_16k)
        lease_before = self._lease_speaker_id
        self._note_spotter(speaker_id, pcm_16k)
        now = time.time()
        if self._lease_speaker_id is not None and now > self._lease_until:
            self._lease_speaker_id = None
            await self._send_idle_silence()
        opened_lease = lease_before is None and self._lease_speaker_id == speaker_id
        on_floor = self._lease_speaker_id is not None and speaker_id == self._lease_speaker_id
        speaking: bool | None = None
        if on_floor:
            self._lease_until = now + max(1.0, float(self.settings.duplex_lease_sec))
            speaking = self.vad.is_speech(speaker_id, pcm_16k)
            if self._discard_tx and speaking and not self._bot_speaking:
                self._discard_tx = False
            if self._bot_speaking and not opened_lease and speaking:
                self._barge_ms += len(pcm_16k) / 32.0
                if self._barge_ms >= _BARGE_IN_MS:
                    await self.interrupt()
            else:
                self._barge_ms = 0.0
            if self._rx_queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._rx_queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self._rx_queue.put_nowait((speaker_id, pcm_16k))
        if self._is_audit_tap_enabled():
            if speaking is None:
                speaking = self.vad.is_speech(speaker_id, pcm_16k)
            self._buffer_audit_pcm(speaker_id, pcm_16k, speaking=speaking)

    async def _duplex_supervisor(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            url = self.settings.duplex_ws_url.strip()
            if not url or self.settings.mode != "duplex":
                await asyncio.sleep(1.0)
                continue
            try:
                ws = await _Rfc6455Client.connect(url)
                self._discard_rx_queue()
                self._ws = ws
                self._ws_connected = True
                backoff = 1.0
                log.info("Connected to Full-Duplex S2S server at %s", url)
                tx_pump = asyncio.create_task(self._ws_tx_pump(ws))
                try:
                    await self._ws_rx_pump(ws)
                finally:
                    tx_pump.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await tx_pump
                    await ws.close()
            except Exception as exc:
                log.debug("Duplex S2S connect/read pending (%s): %s", url, exc)
            finally:
                self._ws = None
                self._ws_connected = False
                self._bot_speaking = False
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except TimeoutError:
                backoff = min(backoff * 2.0, 10.0)

    def _discard_rx_queue(self) -> None:
        """Drop PCM captured while the socket was down.

        The queue holds 256 frames, about five seconds. Sending that backlog
        on connect is her answering speech that has already finished.
        """
        while True:
            try:
                self._rx_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _ws_tx_pump(self, ws: _Rfc6455Client) -> None:
        mixer = SpeakerFrameMixer()
        next_tick = time.monotonic()
        while not self._stop.is_set():
            while True:
                try:
                    speaker_id, pcm_16k = self._rx_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                mixer.push(speaker_id, pcm_16k)
            delay = next_tick - time.monotonic()
            if delay > 0:
                try:
                    speaker_id, pcm_16k = await asyncio.wait_for(self._rx_queue.get(), timeout=delay)
                except TimeoutError:
                    pass
                else:
                    mixer.push(speaker_id, pcm_16k)
                    continue
            frame = mixer.take()
            if frame is not None:
                await ws.send_json(
                    {
                        "type": "input_audio_buffer.append",
                        "sample_rate": 16000,
                        "audio": base64.b64encode(frame).decode("ascii"),
                    }
                )
            now = time.monotonic()
            next_tick += 0.02
            if next_tick < now:
                next_tick = now + 0.02

    async def _ws_rx_pump(self, ws: _Rfc6455Client) -> None:
        while not self._stop.is_set():
            msg = await ws.recv_message()
            if msg is None:
                return
            opcode, payload = msg
            if opcode == 0x2:
                await self.push_duplex_tx_pcm(payload, sample_rate=24000, channels=1)
                continue
            try:
                ev = json.loads(payload.decode("utf-8"))
            except json.JSONDecodeError:
                continue
            etype = str(ev.get("type") or "")
            if etype in ("audio", "response.audio.delta"):
                b64 = str(ev.get("pcm_b64") or ev.get("delta") or "")
                if b64:
                    sr = int(ev.get("sample_rate", 24000))
                    ch = int(ev.get("channels", 1))
                    await self.push_duplex_tx_pcm(base64.b64decode(b64), sample_rate=sr, channels=ch)
            elif etype in ("turn_end", "response.done", "response.audio.done"):
                self._discard_tx = False
                self._barge_ms = 0.0
                if self._active_utterance:
                    await self.ipc.end_voice_utterance(self._active_utterance)
                    self._active_utterance = 0
                self._bot_speaking = False
                await self.ipc.set_duck(False)
            elif etype == "transcript":
                spk = int(ev.get("speaker_id", 0))
                txt = str(ev.get("text") or "").strip()
                if txt:
                    self.note_transcript(spk, txt)
                    # The audit tap already scribes. A socket transcript would write the
                    # same line twice and must not dispatch a second tool call.
                    if self.on_transcript is not None and not self._is_audit_tap_enabled():
                        await self.on_transcript(spk, txt)
            elif etype == "tool_call" and self.on_tool_call is not None:
                spk = int(ev.get("speaker_id", 0))
                name = str(ev.get("name") or ev.get("command") or "")
                args = str(ev.get("args") or "")
                call_id = str(ev.get("call_id") or "")
                reply = await self.on_tool_call(spk, name, args)
                await ws.send_json({"type": "tool_result", "call_id": call_id, "output": reply})

    async def push_duplex_tx_pcm(self, pcm: bytes, *, sample_rate: int = 24000, channels: int = 1) -> None:
        if not pcm or self._discard_tx:
            return
        if self._active_utterance == 0:
            self._active_utterance = self.ipc.next_utterance_id()
            await self.ipc.set_duck(True, self.settings.duck_volume)
        self._bot_speaking = True
        await self.ipc.push_voice_pcm(self._active_utterance, pcm, sample_rate=sample_rate, channels=channels)

    async def speak(self, text: str) -> bool:
        if not text.strip():
            return False
        if self._ws is not None and self._ws_connected:
            with contextlib.suppress(Exception):
                await self._ws.send_json({"type": "input_text", "text": text.strip()})
                return True
        if self.fallback_tts.loaded:
            pcm, sr = await asyncio.to_thread(self.fallback_tts.synthesize_pcm, text.strip())
            if pcm:
                uid = self.ipc.next_utterance_id()
                await self.ipc.push_voice_pcm(uid, pcm, sample_rate=sr, channels=1)
                await self.ipc.end_voice_utterance(uid)
                return True
        return False

    async def speak_stream(self, token_stream: AsyncIterator[str]) -> str:
        chunks = [c async for c in token_stream]
        text = "".join(chunks).strip()
        if text:
            await self.speak(text)
        return text

    async def interrupt(self) -> None:
        self._discard_tx = True
        self._barge_ms = 0.0
        self._active_utterance = 0
        self._bot_speaking = False
        if self._ws is not None and self._ws_connected:
            with contextlib.suppress(Exception):
                await self._ws.send_json({"type": "response.cancel"})
        await self.ipc.flush_voice()
        await self.ipc.set_duck(False)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.settings.mode,
            "engine": "duplex",
            "duplex_ws_url": self.settings.duplex_ws_url,
            "duplex_connected": self._ws_connected,
            "silero_onnx_loaded": self.vad._session is not None,
            "piper_loaded": self.fallback_tts.loaded,
            "queued_rx_frames": self._rx_queue.qsize(),
            "audit_tap_enabled": self._is_audit_tap_enabled(),
            "audit_tap_pending": len(self._audit_tasks),
        }

    async def close(self) -> None:
        self._stop.set()
        for task in list(self._sidecar_tasks):
            task.cancel()
        if self._sidecar_tasks:
            await asyncio.gather(*list(self._sidecar_tasks), return_exceptions=True)
        self._sidecar_tasks.clear()
        for task in list(self._audit_tasks):
            task.cancel()
        if self._audit_tasks:
            await asyncio.gather(*list(self._audit_tasks), return_exceptions=True)
        self._audit_tasks.clear()
        self._audit_buffers.clear()
        if self._owns_audit_stt and self._audit_stt is not None:
            await self._audit_stt.close()
            self._audit_stt = None
            self._owns_audit_stt = False
        if self._supervisor_task:
            self._supervisor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor_task
            self._supervisor_task = None
        await self.interrupt()


def make_voice_frame_header(utterance_id: int, channels: int, sample_rate: int) -> bytes:
    return struct.pack(">IBI", utterance_id, channels, sample_rate)
