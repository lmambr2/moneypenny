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

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient

log = logging.getLogger(__name__)

# One 20 ms frame of detected speech used to cancel her reply. A trailing
# syllable or a noise blip then cut her off mid-word. 160 ms is still inside
# the barge-in budget and ignores a single frame.
_BARGE_IN_MS = 160.0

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


def downsample_24k_to_16k_mono(pcm: bytes) -> bytes:
    """3:2 linear decimation from 24 kHz to 16 kHz mono s16le."""
    if not pcm or len(pcm) < 4:
        return b""
    samples = np.frombuffer(pcm, dtype=np.int16)
    # Linear interpolation: resample from 24k to 16k by taking every 3rd sample and interpolating
    # For 3:2 decimation, we need to interpolate between samples
    out_len = len(samples) * 2 // 3
    indices = np.linspace(0, len(samples) - 1, out_len)
    resampled = np.interp(indices, np.arange(len(samples)), samples.astype(np.float32))
    return resampled.astype(np.int16).tobytes()


class SpeechDetector:
    """In-process ONNX Silero VAD with per-speaker 512-sample rolling accumulator (`B3`) & RMS fallback."""

    def __init__(self, model_path: str, threshold: float = 0.5) -> None:
        self.threshold = threshold
        self._session: Any = None
        self._states: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._sample_accum: dict[int, np.ndarray] = {}
        self._last_decision: dict[int, bool] = {}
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
            except Exception as exc:
                log.debug("Silero VAD inference error, falling back to RMS: %s", exc)

        # Calibrated RMS energy fallback (500 on int16 scale)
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
        self._sample_accum.pop(speaker_id, None)
        self._last_decision.pop(speaker_id, None)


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

    def __init__(self, base_url: str, *, model: str = "", api_key: str = "") -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self.api_key = api_key.strip()
        self._resolved_mode: str | None = None
        self._client = httpx.AsyncClient(timeout=20.0)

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
        if self.base_url.endswith("/asr"):
            return "pcm_asr"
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
                res = await self._post_mode("whisper_cpp", wav_bytes, pcm_16k)
                if res.status_code in (404, 405):
                    res = await self._post_mode("openai", wav_bytes, pcm_16k)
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
            return str(data.get("text") or "").strip()
        except Exception as exc:
            log.warning("STT request failed: %s", exc)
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

    async def push_rx_pcm(
        self,
        speaker_id: int,
        dtx: bool,
        pcm_16k: bytes,
        *,
        sample_rate: int = 16000,
        is_whisper: bool = False,
    ) -> None:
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


@dataclass
class _SpeakerBuffer:
    pcm: bytearray = field(default_factory=bytearray)
    in_speech: bool = False
    last_speech_ms: float = 0.0
    started_ms: float = 0.0


MAX_SPOKEN_CHARS = 220

_SPEECH_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_SPEECH_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_SPEECH_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_SPEECH_URL_RE = re.compile(r"https?://\S+")
_SPEECH_BANG_CMD_RE = re.compile(r"(?<!\w)![a-zA-Z0-9_-]+")


@dataclass(frozen=True, slots=True)
class SidecarReply:
    """Dual-output sidecar result separating full TS chat text from concise spoken TTS text."""

    chat_text: str
    spoken_text: str | None = None


def clean_for_speech(text: str, max_chars: int = MAX_SPOKEN_CHARS) -> str:
    """Strip thinking tags, URLs, markdown syntax, and !commands; trim at a sentence boundary."""
    s = _SPEECH_THINK_RE.sub("", text)
    s = _SPEECH_THINK_UNCLOSED_RE.sub("", s)
    s = _SPEECH_MD_LINK_RE.sub(r"\1", s)
    s = _SPEECH_URL_RE.sub("", s)
    s = _SPEECH_BANG_CMD_RE.sub("", s)
    s = s.replace("**", "").replace("*", "").replace("`", "")
    s = " ".join(s.split())
    if len(s) <= max_chars:
        return s
    cut = s[:max_chars]
    last_end = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
    if last_end >= 40:
        return cut[: last_end + 1]
    trimmed = cut.rsplit(" ", 1)[0].rstrip(",;:")
    return (trimmed + ".") if trimmed else cut.rstrip(",;:") + "."


UtteranceHandler = Callable[[int, str], Awaitable[str | None]]
TranscriptTap = Callable[[int, str], Awaitable[None]]
DuplexToolHandler = Callable[[int, str, str], Awaitable[str]]
# speaker_id, wake payload, deterministic command or None -> SidecarReply or text to inject
SidecarHandler = Callable[[int, str, str | None], Awaitable[SidecarReply | str | None]]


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

    def _max_utterance_bytes(self) -> int:
        return int(max(5.0, float(self.settings.max_utterance_sec)) * 16000 * 2)

    async def push_rx_pcm(
        self,
        speaker_id: int,
        dtx: bool,
        pcm_16k: bytes,
        *,
        sample_rate: int = 16000,
        is_whisper: bool = False,
    ) -> None:
        if self.settings.mode != "cascaded":
            return
        now_ms = time.monotonic() * 1000.0
        buf = self._buffers.setdefault(speaker_id, _SpeakerBuffer())

        if dtx:
            if buf.in_speech and len(buf.pcm) >= 16000:  # >= 0.5 s
                self._schedule_flush(speaker_id, buf)
            return

        speaking = self.vad.is_speech(speaker_id, pcm_16k)
        if speaking:
            if not buf.in_speech:
                buf.in_speech = True
                buf.started_ms = now_ms
            buf.last_speech_ms = now_ms
            buf.pcm.extend(pcm_16k)
            if len(buf.pcm) >= self._max_utterance_bytes():
                self._schedule_flush(speaker_id, buf)
        elif buf.in_speech:
            buf.pcm.extend(pcm_16k)
            if (now_ms - buf.last_speech_ms) >= self.settings.silence_ms:
                self._schedule_flush(speaker_id, buf)

    def _schedule_flush(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.in_speech = False
        self.vad.reset_speaker(speaker_id)
        if len(audio) < 6400:  # < 200 ms
            return
        task = asyncio.create_task(self._process_utterance(speaker_id, audio))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process_utterance(self, speaker_id: int, audio: bytes) -> None:
        transcript = await self.stt.transcribe(audio)
        if not transcript:
            return
        if self.on_transcript is not None:
            with contextlib.suppress(Exception):
                await self.on_transcript(speaker_id, transcript)

        payload = extract_wake_payload(transcript, self.settings.wake_words)
        if payload is None:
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

    async def speak_stream(self, token_stream: AsyncIterator[str]) -> str:
        """Consume an LLM SSE token stream, synthesizing each sentence immediately (`O1`)."""
        full_parts: list[str] = []
        pending = ""
        utterance_id = self.ipc.next_utterance_id()
        sent_any = False

        async for piece in token_stream:
            full_parts.append(piece)
            if not self.settings.reply_in_voice or not self.tts.loaded:
                continue
            pending += piece
            ready, pending = pop_complete_sentences(pending)
            for sentence in ready:
                pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, sentence)
                if pcm:
                    await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
                    sent_any = True

        tail = pending.strip()
        if tail and self.settings.reply_in_voice and self.tts.loaded:
            pcm, sr = await asyncio.to_thread(self.tts.synthesize_pcm, tail)
            if pcm:
                await self.ipc.push_voice_pcm(utterance_id, pcm, sample_rate=sr, channels=1)
                sent_any = True
        if sent_any:
            await self.ipc.end_voice_utterance(utterance_id)
        return "".join(full_parts).strip()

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


def _load_spotter(settings: VoiceSettings) -> Any | None:
    """Build the optional CPU keyword spotter, or None when disabled/unavailable."""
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

    - Streams 16/24 kHz RX PCM frames to `duplex_ws_url` (`ws://127.0.0.1:8999/v1/duplex`)
    - Wake-gated pre-roll ring + optional CPU Sherpa KWS spotter opens the floor cleanly
    - Parallel Whisper sidecar intercepts deterministic `!commands` (LLM off by default)
    - Instant `<200 ms` natural barge-in: human speech flushes Rust Bus B & cancels S2S turn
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
        stt_api_key: str = "",
    ) -> None:
        self.settings = settings
        self.ipc = ipc
        self.on_tool_call = on_tool_call
        self.on_transcript = on_transcript
        self.on_sidecar = on_sidecar
        self.vad = SpeechDetector(settings.silero_vad_path, settings.vad_threshold)
        self.fallback_tts = ResidentPiperTts(settings.piper_model_path)
        self.stt = (
            WhisperServerClient(settings.whisper_url, model=settings.whisper_model, api_key=stt_api_key)
            if settings.duplex_parallel_stt
            else None
        )
        self._spotter: Any | None = _load_spotter(settings)
        self._buffers: dict[int, _SpeakerBuffer] = {}
        self._preroll: dict[int, deque[tuple[bytes, int]]] = {}
        self._last_rx_mono: dict[int, float] = {}
        self._spotter_flushed: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._active_utterance: int = 0
        self._bot_speaking: bool = False
        self._barge_ms: float = 0.0
        self._ws_connected: bool = False
        self._ws: _Rfc6455Client | None = None
        self._stop = asyncio.Event()
        self._rx_queue: asyncio.Queue[tuple[int, bytes, int]] = asyncio.Queue(maxsize=256)
        self._supervisor_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._lease_speaker_id: int | None = None
        self._lease_expires_at: float = 0.0
        self._channel_human_count: int = 0
        # Two frames (160 ms) before the mixer starts, so a late frame does not
        # open a hole. After that, each frame goes straight through.
        self._tx_hold: list[tuple[bytes, int, int]] = []
        self._tx_primed = False
        self._current_utterance_seq: int = 0
        self._tx_idle_event = asyncio.Event()
        self._tx_idle_event.set()

    def _enqueue_rx(self, speaker_id: int, pcm: bytes, sample_rate: int) -> None:
        if self._rx_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._rx_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._rx_queue.put_nowait((speaker_id, pcm, sample_rate))

    def _preroll_push(self, speaker_id: int, pcm: bytes, sample_rate: int) -> None:
        maxlen = 80 if self._spotter is not None else 200
        ring = self._preroll.get(speaker_id)
        if ring is None or ring.maxlen != maxlen:
            ring = deque(ring or (), maxlen=maxlen)
            self._preroll[speaker_id] = ring
        ring.append((pcm, sample_rate))

    def _open_lease_and_flush_preroll(self, speaker_id: int, now: float) -> None:
        was_leased = self._lease_speaker_id == speaker_id and self._lease_expires_at > now
        self._lease_speaker_id = int(speaker_id)
        self._lease_expires_at = now + max(1.0, float(self.settings.duplex_lease_sec))
        if not was_leased:
            ring = self._preroll.pop(speaker_id, None)
            if ring:
                for buffered_pcm, buffered_rate in ring:
                    self._enqueue_rx(speaker_id, buffered_pcm, buffered_rate)

    def _discard_rx_queue(self) -> None:
        """Drop stale PCM captured while offline or superseded by a deterministic command."""
        while True:
            try:
                self._rx_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def _flush_spotter_if_pending(self, speaker_id: int) -> bool:
        spotter = self._spotter
        if spotter is None or speaker_id in self._spotter_flushed:
            return False
        self._spotter_flushed.add(speaker_id)
        hit = spotter.flush(speaker_id)
        if hit:
            self.note_transcript(speaker_id, hit)
            return True
        return False

    def _note_spotter(self, speaker_id: int, pcm_16k: bytes) -> bool:
        spotter = self._spotter
        if spotter is None:
            return False
        hit = spotter.feed(speaker_id, pcm_16k)
        if hit:
            self.note_transcript(speaker_id, hit)
            return True
        return False

    def remove_speaker(self, speaker_id: int) -> None:
        self._preroll.pop(speaker_id, None)
        self._buffers.pop(speaker_id, None)
        self._last_rx_mono.pop(speaker_id, None)
        self._spotter_flushed.discard(speaker_id)
        self.vad.reset_speaker(speaker_id)
        if self._spotter is not None:
            self._spotter.remove_speaker(speaker_id)

    def note_transcript(self, speaker_id: int, text: str) -> None:
        """Open or refresh the duplex lease when a transcript contains a wake word."""
        if extract_wake_payload(text, self.settings.wake_words) is None:
            return
        self._open_lease_and_flush_preroll(speaker_id, time.time())

    def set_channel_human_count(self, count: int) -> None:
        self._channel_human_count = max(0, int(count))

    def start(self) -> None:
        if self._supervisor_task is None or self._supervisor_task.done():
            self._stop.clear()
            self._supervisor_task = asyncio.create_task(self._duplex_supervisor(), name="duplex-s2s")
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._silence_watchdog(), name="duplex-watchdog")

    async def _silence_watchdog(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=0.10)
                return
            except TimeoutError:
                pass
            now_mono = time.monotonic()
            now_ms = now_mono * 1000.0
            for spk, last_t in list(self._last_rx_mono.items()):
                if (now_mono - last_t) >= 0.18:
                    self._flush_spotter_if_pending(spk)
                if self.settings.duplex_parallel_stt:
                    buf = self._buffers.get(spk)
                    if buf is not None and buf.in_speech and (now_ms - buf.last_speech_ms) >= self.settings.silence_ms:
                        self._schedule_sidecar_flush(spk, buf)

    async def push_rx_pcm(
        self,
        speaker_id: int,
        dtx: bool,
        pcm_16k: bytes,
        *,
        sample_rate: int = 16000,
        is_whisper: bool = False,
    ) -> None:
        if self.settings.mode != "duplex":
            return
        if dtx or not pcm_16k:
            self._flush_spotter_if_pending(speaker_id)
            if self.settings.duplex_parallel_stt:
                buf = self._buffers.get(speaker_id)
                if buf is not None and buf.in_speech and len(buf.pcm) >= 6400:
                    self._schedule_sidecar_flush(speaker_id, buf)
            return
        if self._supervisor_task is None:
            self.start()
        self._last_rx_mono[speaker_id] = time.monotonic()
        self._spotter_flushed.discard(speaker_id)
        pcm_for_vad = pcm_16k if sample_rate == 16000 else downsample_24k_to_16k_mono(pcm_16k)
        need_vad = self.settings.duplex_parallel_stt or self._bot_speaking
        speech = self.vad.is_speech(speaker_id, pcm_for_vad) if need_vad else False
        if self.settings.duplex_parallel_stt:
            self._feed_sidecar(speaker_id, pcm_for_vad, speech)

        now = time.time()
        if self._lease_speaker_id is not None and self._lease_expires_at <= now:
            self._current_utterance_seq += 1
            if self._ws is not None and self._ws_connected:
                await self._ws.send_json({"type": "idle_silence"})
            self._lease_speaker_id = None
            self._preroll.pop(speaker_id, None)
            return

        if self._lease_speaker_id != speaker_id:
            self._preroll_push(speaker_id, pcm_16k, sample_rate)
            opened = self._note_spotter(speaker_id, pcm_for_vad)
            if not opened and self._lease_speaker_id is None and (
                is_whisper or (self._channel_human_count == 1 and not self.settings.duplex_require_wake)
            ):
                self._open_lease_and_flush_preroll(speaker_id, now)
                opened = True
            if opened and self._bot_speaking and speech:
                self._current_utterance_seq += 1
                await self.interrupt()
            return

        self._lease_expires_at = now + max(1.0, float(self.settings.duplex_lease_sec))
        if self._barge_in_due(speech, pcm_for_vad):
            self._current_utterance_seq += 1
            await self.interrupt()
        self._enqueue_rx(speaker_id, pcm_16k, sample_rate)

    def _feed_sidecar(self, speaker_id: int, pcm_16k: bytes, speech: bool) -> None:
        """Parallel Whisper tap. Does not send this audio to PersonaPlex."""
        now_ms = time.monotonic() * 1000.0
        buf = self._buffers.setdefault(speaker_id, _SpeakerBuffer())
        if speech:
            if not buf.in_speech:
                buf.in_speech = True
                buf.started_ms = now_ms
                self._current_utterance_seq += 1
            buf.last_speech_ms = now_ms
            buf.pcm.extend(pcm_16k)
            if len(buf.pcm) >= int(max(5.0, float(self.settings.max_utterance_sec)) * 16000 * 2):
                self._schedule_sidecar_flush(speaker_id, buf)
        elif buf.in_speech:
            buf.pcm.extend(pcm_16k)
            if (now_ms - buf.last_speech_ms) >= self.settings.silence_ms:
                self._schedule_sidecar_flush(speaker_id, buf)

    def _schedule_sidecar_flush(self, speaker_id: int, buf: _SpeakerBuffer) -> None:
        audio = bytes(buf.pcm)
        buf.pcm.clear()
        buf.in_speech = False
        self.vad.reset_speaker(speaker_id)
        if len(audio) < 6400:
            return
        task = asyncio.create_task(self._process_sidecar(speaker_id, audio))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process_sidecar(self, speaker_id: int, audio: bytes) -> None:
        if self.stt is None:
            return
        transcript = await self.stt.transcribe(audio)
        if not transcript:
            return
        await self.handle_sidecar_text(speaker_id, transcript)

    async def handle_sidecar_text(self, speaker_id: int, transcript: str) -> None:
        """Option 1 sidecar: PersonaPlex answers live speech; sidecar overrides on commands/RAG."""
        if self.on_transcript is not None:
            with contextlib.suppress(Exception):
                await self.on_transcript(speaker_id, transcript)
        payload = extract_wake_payload(transcript, self.settings.wake_words)
        if payload is None:
            return
        self.note_transcript(speaker_id, transcript)
        if self.on_sidecar is None or not payload.strip():
            return
        accepted, det_cmd = voice_command_shape_ok(payload, self.settings.user_aliases)
        if not accepted:
            return
        seq = self._current_utterance_seq
        raw_reply = await self.on_sidecar(speaker_id, payload, det_cmd)
        if raw_reply is None:
            return
        spoken = raw_reply.spoken_text if isinstance(raw_reply, SidecarReply) else raw_reply
        if not spoken or not spoken.strip():
            return
        if seq != self._current_utterance_seq:
            log.debug("Dropping stale sidecar injection (seq %d != %d)", seq, self._current_utterance_seq)
            return
        if det_cmd is None and self._bot_speaking:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._tx_idle_event.wait(), timeout=0.6)
            if seq != self._current_utterance_seq:
                log.debug(
                    "Dropping stale sidecar injection after pause wait (seq %d != %d)",
                    seq,
                    self._current_utterance_seq,
                )
                return
        cleaned = clean_for_speech(spoken)
        if not cleaned:
            return
        self._preroll.pop(speaker_id, None)
        self._discard_rx_queue()
        self._tx_hold.clear()
        self._tx_primed = False
        self._barge_ms = 0.0
        if self._bot_speaking or self._active_utterance:
            self._active_utterance = 0
            self._bot_speaking = False
            self._tx_idle_event.set()
            await self.ipc.flush_voice()
        if self._ws is not None and self._ws_connected:
            await self._ws.send_json({"type": "inject_tool_answer", "text": cleaned, "filler": "Right."})
        elif self.fallback_tts.loaded:
            await self.speak(cleaned)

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
                had_active = bool(self._active_utterance or self._bot_speaking)
                active_uid = self._active_utterance
                self._ws = None
                self._ws_connected = False
                self._tx_hold.clear()
                self._tx_primed = False
                self._active_utterance = 0
                self._bot_speaking = False
                self._barge_ms = 0.0
                self._tx_idle_event.set()
                if had_active:
                    if active_uid:
                        with contextlib.suppress(Exception):
                            await self.ipc.end_voice_utterance(active_uid)
                    with contextlib.suppress(Exception):
                        await self.ipc.set_duck(False)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except TimeoutError:
                backoff = min(backoff * 2.0, 10.0)

    async def _ws_tx_pump(self, ws: _Rfc6455Client) -> None:
        while not self._stop.is_set():
            speaker_id, pcm_16k, sample_rate = await self._rx_queue.get()
            await ws.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "speaker_id": speaker_id,
                    "sample_rate": sample_rate,
                    "audio": base64.b64encode(pcm_16k).decode("ascii"),
                }
            )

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
                await self._finish_duplex_tx()
            elif etype == "transcript":
                spk = int(ev.get("speaker_id", 0))
                txt = str(ev.get("text") or "").strip()
                if txt:
                    self.note_transcript(spk, txt)
                    if self.on_transcript is not None:
                        await self.on_transcript(spk, txt)
            elif etype == "tool_call" and self.on_tool_call is not None:
                spk = int(ev.get("speaker_id", 0))
                name = str(ev.get("name") or ev.get("command") or "")
                args = str(ev.get("args") or "")
                call_id = str(ev.get("call_id") or "")
                reply = await self.on_tool_call(spk, name, args)
                await ws.send_json({"type": "tool_result", "call_id": call_id, "output": reply})

    async def push_duplex_tx_pcm(self, pcm: bytes, *, sample_rate: int = 24000, channels: int = 1) -> None:
        if not pcm:
            return
        self._bot_speaking = True
        self._tx_idle_event.clear()
        # The lease used to run from the last thing you said. Her reply ate
        # that time, and an 8 s pause then wiped the conversation before the
        # next sentence.
        self._touch_lease()
        if self._tx_primed:
            await self._send_tx_frame(pcm, sample_rate=sample_rate, channels=channels)
            return
        self._tx_hold.append((pcm, sample_rate, channels))
        if len(self._tx_hold) < 2:
            return
        self._tx_primed = True
        await self._release_tx_hold()

    async def _release_tx_hold(self) -> None:
        while self._tx_hold:
            pcm, sample_rate, channels = self._tx_hold.pop(0)
            await self._send_tx_frame(pcm, sample_rate=sample_rate, channels=channels)

    async def _send_tx_frame(self, pcm: bytes, *, sample_rate: int, channels: int) -> None:
        if self._active_utterance == 0:
            self._active_utterance = self.ipc.next_utterance_id()
            await self.ipc.set_duck(True, self.settings.duck_volume)
            lead_in = b"\x00\x00" * ((sample_rate // 25) * max(1, channels))
            pcm = lead_in + pcm
        await self.ipc.push_voice_pcm(self._active_utterance, pcm, sample_rate=sample_rate, channels=channels)

    async def _finish_duplex_tx(self) -> None:
        await self._release_tx_hold()
        self._tx_primed = False
        self._bot_speaking = False
        self._barge_ms = 0.0
        self._tx_idle_event.set()
        if self._active_utterance:
            await self.ipc.end_voice_utterance(self._active_utterance)
            self._active_utterance = 0
        await self.ipc.set_duck(False)

    def _touch_lease(self) -> None:
        if self._lease_speaker_id is None:
            return
        self._lease_expires_at = time.time() + max(1.0, float(self.settings.duplex_lease_sec))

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

    def _barge_in_due(self, speech: bool, pcm_16k: bytes) -> bool:
        """True once speech has run for `_BARGE_IN_MS` while she is talking."""
        if not self._bot_speaking or not speech or not pcm_16k:
            self._barge_ms = 0.0
            return False
        self._barge_ms += (len(pcm_16k) // 2) / 16000.0 * 1000.0
        return self._barge_ms >= _BARGE_IN_MS

    async def interrupt(self) -> None:
        self._tx_hold.clear()
        self._tx_primed = False
        self._active_utterance = 0
        self._bot_speaking = False
        self._barge_ms = 0.0
        self._tx_idle_event.set()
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
            "kws_loaded": self._spotter is not None,
            "queued_rx_frames": self._rx_queue.qsize(),
        }

    async def close(self) -> None:
        self._stop.set()
        for task in list(self._tasks):
            task.cancel()
        if self._watchdog_task:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
            self._watchdog_task = None
        if self._supervisor_task:
            self._supervisor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor_task
            self._supervisor_task = None
        await self.interrupt()


def make_voice_frame_header(utterance_id: int, channels: int, sample_rate: int) -> bytes:
    return struct.pack(">IBI", utterance_id, channels, sample_rate)
