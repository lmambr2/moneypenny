"""Cascaded voice: ONNX Silero VAD, resident whisper-server, and sentence TTS.

Speech is a resident CosyVoice server on the loopback. Piper stays loaded and
speaks only when that server does not answer. Nothing in this module starts a
TTS process per sentence.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import math
import re
import time
import wave
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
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


class SpeechAborted(Exception):
    """The in-flight CosyVoice request was cancelled by interrupt()."""


def resample_24k_mono_to_48k_stereo(pcm: bytes) -> bytes:
    """Whole-sentence 24 kHz mono s16le to 48 kHz stereo s16le.

    One pass over the sentence. Chunking this per 20 ms frame clamps each
    chunk's last sample against itself and clicks.
    """
    usable = len(pcm) - (len(pcm) % 2)
    if usable < 2:
        return b""
    source = np.frombuffer(pcm[:usable], dtype="<i2").astype(np.float32)
    count = int(source.size)
    up = np.empty(count * 2, dtype=np.float32)
    up[0::2] = source
    if count == 1:
        up[1] = source[0]
    else:
        up[1:-1:2] = (source[:-1] + source[1:]) * 0.5
        up[-1] = source[-1]
    mono = np.clip(np.rint(up), -32768, 32767).astype(np.int16)
    stereo = np.empty(mono.size * 2, dtype=np.int16)
    stereo[0::2] = mono
    stereo[1::2] = mono
    return stereo.tobytes()


class CosyVoiceClient:
    """POST /v1/audio/speech. The voice is fixed on the server, not in the body."""

    def __init__(self, base_url: str, client: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._owned: httpx.AsyncClient | None = None
        self._call: asyncio.Task[bytes] | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned is None:
            self._owned = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=0.4))
        return self._owned

    def abort(self) -> None:
        task = self._call
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        self.abort()
        owned = self._owned
        self._owned = None
        if owned is not None:
            await owned.aclose()

    async def synthesize_pcm(self, text: str) -> bytes:
        task = asyncio.create_task(self._post(text))
        self._call = task
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                if not task.done():
                    task.cancel()
                raise
            raise SpeechAborted from None
        finally:
            if self._call is task:
                self._call = None

    async def _post(self, text: str) -> bytes:
        client = await self._http()
        response = await client.post(
            f"{self.base_url}/v1/audio/speech",
            json={"input": text, "response_format": "pcm", "spoken_disclaimer": False},
        )
        response.raise_for_status()
        return bytes(response.content)


class CascadedVoiceEngine:
    """Per-speaker Silero VAD -> GPU whisper-server -> handler -> sentence TTS on Bus B."""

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
        tts_url = settings.tts_url.strip().rstrip("/")
        self._cosy = CosyVoiceClient(tts_url) if tts_url else None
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

    def _can_speak(self) -> bool:
        return self._cosy is not None or self.tts.loaded

    async def _render_sentence(self, sentence: str) -> tuple[bytes, int, int] | None:
        """PCM, rate, channels. None means interrupt() aborted the request."""
        if self._cosy is not None:
            try:
                raw = await self._cosy.synthesize_pcm(sentence)
            except SpeechAborted:
                return None
            except httpx.HTTPError as exc:
                log.warning("cosyvoice tts failed open to piper: %s", exc)
            else:
                if raw:
                    return resample_24k_mono_to_48k_stereo(raw), 48000, 2
        if not self.tts.loaded:
            return b"", 22050, 1
        pcm, rate = await asyncio.to_thread(self.tts.synthesize_pcm, sentence)
        return pcm, rate, 1

    async def _emit_sentence(self, sentence: str, generation: int, utterance_id: int) -> str:
        if generation != self._speak_gen:
            return "stop"
        try:
            rendered = await self._render_sentence(sentence)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            return "stop"
        if rendered is None or generation != self._speak_gen:
            return "stop"
        pcm, sample_rate, channels = rendered
        if not pcm:
            return "skip"
        await self.ipc.push_voice_pcm(
            utterance_id, pcm, sample_rate=sample_rate, channels=channels
        )
        return "pushed"

    async def speak(self, text: str) -> bool:
        if not text.strip() or not self._can_speak():
            return False
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
        generation = self._speak_gen
        utterance_id = self.ipc.next_utterance_id()
        sent_any = False
        for sentence in sentences:
            outcome = await self._emit_sentence(sentence, generation, utterance_id)
            if outcome == "stop":
                break
            if outcome == "pushed":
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
            if not self.settings.reply_in_voice or not self._can_speak():
                continue
            pending += piece
            ready, pending = pop_complete_sentences(pending)
            for sentence in ready:
                outcome = await self._emit_sentence(sentence, generation, utterance_id)
                if outcome == "stop":
                    break
                if outcome == "pushed":
                    sent_any = True
            if generation != self._speak_gen:
                break

        cancelled = generation != self._speak_gen
        tail = pending.strip()
        if tail and not cancelled and self.settings.reply_in_voice and self._can_speak():
            outcome = await self._emit_sentence(tail, generation, utterance_id)
            if outcome == "pushed":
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
        if self._cosy is not None:
            self._cosy.abort()
        await self.ipc.flush_voice()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.settings.mode,
            "engine": "cascaded",
            "silero_onnx_loaded": self.vad._session is not None,
            "piper_loaded": self.tts.loaded,
            "piper_sample_rate": self.tts.sample_rate,
            "tts_url": self.settings.tts_url,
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
        if self._cosy is not None:
            await self._cosy.close()
        await self.stt.close()
