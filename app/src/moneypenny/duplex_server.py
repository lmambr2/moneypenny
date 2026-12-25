"""Local full-duplex speech-to-speech WebSocket server matching `DuplexVoiceEngine`.

Zero extra third-party WebSocket dependencies: uses stdlib `asyncio.start_server`
and RFC 6455 framing, plus `httpx`, ONNX Silero VAD (`SpeechDetector`),
`WhisperServerClient`, and in-process `ResidentPiperTts`.

Protocol (`GET /health` + `GET /v1/duplex`):
- Client -> Server:
  - `input_audio_buffer.append` (`speaker_id`, `sample_rate`, `audio` base64 s16le)
  - `input_text` (`text`)
  - `response.cancel`
  - `tool_result` (`call_id`, `output`)
- Server -> Client:
  - `transcript` (`speaker_id`, `text`)
  - `tool_call` (`speaker_id`, `call_id`, `name`, `args`)
  - `response.audio.delta` (`sample_rate`, `channels`, `delta` base64 s16le)
  - `response.done`
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import struct
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from moneypenny.voice import (
    ResidentPiperTts,
    SpeechDetector,
    WhisperServerClient,
    extract_wake_payload,
    pcm16_to_wav_bytes,
)

log = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_PAYLOAD = 4 * 1024 * 1024
_DEFAULT_SYSTEM_PROMPT = (
    "You are Colonel Moneypenny, a concise, sharp British military operations officer "
    "answering over live TeamSpeak voice. Keep spoken replies brief and natural."
)

SttCallback = Callable[[bytes], Awaitable[str]]
LlmCallback = Callable[[int, str, bytes | None, Callable[[str, str], Awaitable[str]]], Awaitable[str]]
TtsCallback = Callable[[str], Awaitable[tuple[bytes, int]]]


@dataclass(slots=True)
class DuplexServerConfig:
    host: str = "127.0.0.1"
    port: int = 8999
    llm_url: str = "http://127.0.0.1:11434/v1"
    llm_model: str = "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL"
    audio_native: bool = False
    stt_url: str = "http://127.0.0.1:9000"
    stt_model: str = ""
    tts_url: str = ""
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"
    piper_model_path: str = "/opt/moneypenny/models/piper/en_GB-cori-medium.onnx"
    silero_vad_path: str = "/opt/moneypenny/models/silero/silero_vad.onnx"
    vad_threshold: float = 0.5
    silence_ms: int = 650
    max_utterance_sec: float = 30.0
    wake_words: list[str] = field(default_factory=list)
    llm_api_key: str = ""
    stt_api_key: str = ""
    system_prompt: str = _DEFAULT_SYSTEM_PROMPT
    chunk_bytes: int = 16384

    @classmethod
    def from_env(cls, *, host: str | None = None, port: int | None = None) -> DuplexServerConfig:
        raw_wake = os.environ.get("DUPLEX_WAKE_WORDS", "").strip()
        wake_words = [w.strip().lower() for w in raw_wake.split(",") if w.strip()] if raw_wake else []
        return cls(
            host=host or os.environ.get("DUPLEX_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=int(port if port is not None else os.environ.get("DUPLEX_PORT", "8999")),
            llm_url=os.environ.get("DUPLEX_LLM_URL", "http://127.0.0.1:11434/v1").strip(),
            llm_model=os.environ.get(
                "DUPLEX_LLM_MODEL", "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL"
            ).strip(),
            audio_native=os.environ.get("DUPLEX_AUDIO_NATIVE", "0").strip().lower() in ("1", "true", "yes"),
            stt_url=os.environ.get("DUPLEX_STT_URL", "http://127.0.0.1:9000").strip(),
            stt_model=os.environ.get("DUPLEX_STT_MODEL", "").strip(),
            tts_url=os.environ.get("DUPLEX_TTS_URL", "").strip(),
            tts_model=os.environ.get("DUPLEX_TTS_MODEL", "tts-1").strip(),
            tts_voice=os.environ.get("DUPLEX_TTS_VOICE", "alloy").strip(),
            piper_model_path=os.environ.get(
                "DUPLEX_PIPER_MODEL", "/opt/moneypenny/models/piper/en_GB-cori-medium.onnx"
            ).strip(),
            silero_vad_path=os.environ.get(
                "DUPLEX_SILERO_MODEL", "/opt/moneypenny/models/silero/silero_vad.onnx"
            ).strip(),
            vad_threshold=float(os.environ.get("DUPLEX_VAD_THRESHOLD", "0.5")),
            silence_ms=int(os.environ.get("DUPLEX_SILENCE_MS", "650")),
            max_utterance_sec=float(os.environ.get("DUPLEX_MAX_UTTERANCE_SEC", "30.0")),
            wake_words=wake_words,
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            stt_api_key=os.environ.get("STT_API_KEY", "").strip(),
        )


def _base_v1(url: str) -> str:
    u = url.strip().rstrip("/")
    if not u:
        return ""
    return u if u.endswith("/v1") else f"{u}/v1"


@dataclass
class _SpeakerTurnBuf:
    pcm: bytearray = field(default_factory=bytearray)
    in_speech: bool = False
    last_speech_ms: float = 0.0
    sample_rate: int = 16000


class _ServerWsConn:
    """Minimal RFC 6455 server-side frame reader/writer (unmasked S2C, masked C2S)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self._lock = asyncio.Lock()
        self.closed = False

    async def send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            return
        n = len(payload)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack(">H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack(">Q", n))
        async with self._lock:
            if self.closed:
                return
            try:
                self.writer.write(bytes(hdr) + payload)
                await self.writer.drain()
            except OSError:
                self.closed = True

    async def send_json(self, obj: dict[str, Any]) -> None:
        await self.send_frame(0x1, json.dumps(obj).encode("utf-8"))

    async def recv_message(self) -> tuple[int, bytes] | None:
        while True:
            try:
                head = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, OSError):
                return None
            opcode = head[0] & 0x0F
            masked = (head[1] & 0x80) != 0
            length = head[1] & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", await self.reader.readexactly(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", await self.reader.readexactly(8))
            if length > _MAX_WS_PAYLOAD:
                raise ValueError("Oversized WebSocket payload")
            mask_key = await self.reader.readexactly(4) if masked else b""
            payload = await self.reader.readexactly(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                await self.send_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x2):
                return opcode, payload

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with contextlib.suppress(OSError):
            self.writer.close()
            await self.writer.wait_closed()


class DuplexServer:
    """Self-hosted full-duplex speech-to-speech bridge compatible with `DuplexVoiceEngine`."""

    def __init__(
        self,
        config: DuplexServerConfig,
        *,
        stt_fn: SttCallback | None = None,
        llm_fn: LlmCallback | None = None,
        tts_fn: TtsCallback | None = None,
    ) -> None:
        self.config = config
        self._custom_stt = stt_fn
        self._custom_llm = llm_fn
        self._custom_tts = tts_fn
        self.vad = SpeechDetector(config.silero_vad_path, config.vad_threshold)
        self.stt = WhisperServerClient(
            config.stt_url,
            model=config.stt_model,
            api_key=config.stt_api_key,
        )
        self.tts = ResidentPiperTts(config.piper_model_path) if not config.tts_url else None
        self._http = httpx.AsyncClient(timeout=60.0)
        self._server: asyncio.Server | None = None
        self.bound_port: int = config.port

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, self.config.host, self.config.port)
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])
        log.info("Duplex S2S server listening on %s:%d", self.config.host, self.bound_port)

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.stt.close()
        await self._http.aclose()

    def _llm_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.config.llm_api_key:
            headers["Authorization"] = f"Bearer {self.config.llm_api_key}"
        return headers

    async def _transcribe(self, pcm_16k: bytes) -> str:
        if self._custom_stt is not None:
            return await self._custom_stt(pcm_16k)
        return await self.stt.transcribe(pcm_16k)

    async def _synthesize(self, text: str) -> tuple[bytes, int]:
        if not text.strip():
            return b"", 22050
        if self._custom_tts is not None:
            return await self._custom_tts(text.strip())
        if self.config.tts_url:
            endpoint = self.config.tts_url.rstrip("/")
            if not endpoint.endswith("/audio/speech"):
                endpoint = f"{_base_v1(endpoint)}/audio/speech"
            res = await self._http.post(
                endpoint,
                headers=self._llm_headers(),
                json={
                    "model": self.config.tts_model,
                    "voice": self.config.tts_voice,
                    "input": text.strip(),
                    "response_format": "pcm",
                },
            )
            if res.status_code == 200 and res.content:
                return res.content, 24000
            return b"", 24000
        if self.tts is not None and self.tts.loaded:
            return await asyncio.to_thread(self.tts.synthesize_pcm, text.strip())
        return b"", 22050

    async def _run_llm_turn(
        self,
        speaker_id: int,
        user_text: str,
        wav_bytes: bytes | None,
        call_tool: Callable[[str, str], Awaitable[str]],
    ) -> str:
        if self._custom_llm is not None:
            return await self._custom_llm(speaker_id, user_text, wav_bytes, call_tool)
        base = _base_v1(self.config.llm_url)
        if not base or not self.config.llm_model:
            return ""
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "execute_bot_command",
                    "description": "Run a safe deterministic Moneypenny command on behalf of the speaker.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "args": {"type": "string"},
                        },
                        "required": ["command"],
                    },
                },
            }
        ]
        user_content: Any
        if wav_bytes is not None and self.config.audio_native:
            user_content = [
                {
                    "type": "input_audio",
                    "input_audio": {
                        "data": base64.b64encode(wav_bytes).decode("ascii"),
                        "format": "wav",
                    },
                }
            ]
            if user_text:
                user_content.append({"type": "text", "text": user_text})
        else:
            user_content = user_text

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.config.system_prompt},
            {"role": "user", "content": user_content},
        ]
        for _ in range(3):
            res = await self._http.post(
                f"{base}/chat/completions",
                headers=self._llm_headers(),
                json={
                    "model": self.config.llm_model,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "temperature": 0.4,
                    "max_tokens": 512,
                },
            )
            if res.status_code != 200:
                log.warning("Duplex LLM request failed with status %d", res.status_code)
                return ""
            choices = res.json().get("choices") or []
            if not choices:
                return ""
            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return str(msg.get("content") or "").strip()
            messages.append(msg)
            for idx, tc in enumerate(tool_calls[:4]):
                tc_id = str(tc.get("id") or f"call_{idx}")
                fn = tc.get("function") or {}
                raw_args = str(fn.get("arguments") or "{}")
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    parsed = {}
                cmd = str(parsed.get("command") or fn.get("name") or "").strip()
                cmd_args = str(parsed.get("args") or "").strip()
                output = await call_tool(cmd, cmd_args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": str(fn.get("name") or cmd),
                        "content": output,
                    }
                )
        return ""

    async def _send_http(
        self, writer: asyncio.StreamWriter, status: str, content_type: str, body: bytes
    ) -> None:
        resp = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
        except (TimeoutError, OSError):
            writer.close()
            return
        parts = req_line.decode("latin1").strip().split()
        if len(parts) < 2:
            await self._send_http(writer, "400 Bad Request", "text/plain", b"Bad Request")
            return
        method, raw_path = parts[0], parts[1]
        path = raw_path.split("?", 1)[0]
        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("latin1").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if method == "GET" and path == "/health":
            payload = json.dumps(
                {
                    "status": "ok",
                    "protocol": "moneypenny-duplex-v1",
                    "audio_native": self.config.audio_native,
                    "llm_model": self.config.llm_model,
                    "piper_loaded": bool(self.tts and self.tts.loaded),
                    "silero_loaded": self.vad._session is not None,
                }
            ).encode("utf-8")
            await self._send_http(writer, "200 OK", "application/json", payload)
            return

        if method != "GET" or path != "/v1/duplex":
            await self._send_http(writer, "404 Not Found", "text/plain", b"Not Found")
            return

        ws_key = headers.get("sec-websocket-key", "")
        if not ws_key:
            await self._send_http(writer, "400 Bad Request", "text/plain", b"Missing Sec-WebSocket-Key")
            return

        accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii"), usedforsecurity=False).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(handshake)
        await writer.drain()

        conn = _ServerWsConn(reader, writer)
        await self._run_ws_session(conn)

    async def _run_ws_session(self, conn: _ServerWsConn) -> None:
        buffers: dict[int, _SpeakerTurnBuf] = {}
        pending_tools: dict[str, asyncio.Future[str]] = {}
        active_turn: asyncio.Task[None] | None = None
        turn_gen = 0
        bg_tasks: set[asyncio.Task[None]] = set()

        async def _cancel_active() -> None:
            nonlocal active_turn, turn_gen
            turn_gen += 1
            if active_turn is not None and not active_turn.done():
                active_turn.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await active_turn
            active_turn = None

        async def _stream_speech(my_gen: int, text: str) -> None:
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
            sent_any = False
            for sentence in sentences:
                if my_gen != turn_gen or conn.closed:
                    return
                pcm, sr = await self._synthesize(sentence)
                if my_gen != turn_gen or conn.closed:
                    return
                if not pcm:
                    continue
                step = max(2, self.config.chunk_bytes)
                for off in range(0, len(pcm), step):
                    if my_gen != turn_gen or conn.closed:
                        return
                    chunk = pcm[off : off + step]
                    await conn.send_json(
                        {
                            "type": "response.audio.delta",
                            "sample_rate": sr,
                            "channels": 1,
                            "delta": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                    sent_any = True
                    await asyncio.sleep(0)
            if sent_any and my_gen == turn_gen and not conn.closed:
                await conn.send_json({"type": "response.done"})

        async def _execute_speech_turn(my_gen: int, speaker_id: int, audio: bytes) -> None:
            async def _call_tool(name: str, args: str) -> str:
                call_id = uuid.uuid4().hex[:12]
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[str] = loop.create_future()
                pending_tools[call_id] = fut
                await conn.send_json(
                    {
                        "type": "tool_call",
                        "speaker_id": speaker_id,
                        "call_id": call_id,
                        "name": name,
                        "args": args,
                    }
                )
                try:
                    return await asyncio.wait_for(fut, timeout=10.0)
                except TimeoutError:
                    return "Tool execution timed out."
                finally:
                    pending_tools.pop(call_id, None)

            wav_bytes: bytes | None = pcm16_to_wav_bytes(audio, 16000) if self.config.audio_native else None
            transcript = ""
            if not self.config.audio_native:
                transcript = (await self._transcribe(audio)).strip()
                if my_gen != turn_gen or conn.closed or not transcript:
                    return
                await conn.send_json({"type": "transcript", "speaker_id": speaker_id, "text": transcript})
                if self.config.wake_words:
                    payload = extract_wake_payload(transcript, self.config.wake_words)
                    if not payload:
                        return
                    transcript = payload

            reply = (await self._run_llm_turn(speaker_id, transcript, wav_bytes, _call_tool)).strip()
            if my_gen != turn_gen or conn.closed or not reply:
                return
            await _stream_speech(my_gen, reply)

        def _launch_turn(coro: Awaitable[None]) -> None:
            nonlocal active_turn
            task = asyncio.create_task(coro)  # type: ignore[arg-type]
            active_turn = task
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

        try:
            while not conn.closed:
                msg = await conn.recv_message()
                if msg is None:
                    break
                opcode, payload = msg
                if opcode != 0x1:
                    continue
                try:
                    ev = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                etype = str(ev.get("type") or "")
                if etype == "response.cancel":
                    await _cancel_active()
                elif etype == "tool_result":
                    cid = str(ev.get("call_id") or "")
                    fut = pending_tools.get(cid)
                    if fut is not None and not fut.done():
                        fut.set_result(str(ev.get("output") or ""))
                elif etype == "input_text":
                    text = str(ev.get("text") or "").strip()
                    if text:
                        await _cancel_active()
                        my_gen = turn_gen
                        _launch_turn(_stream_speech(my_gen, text))
                elif etype == "input_audio_buffer.append":
                    spk = int(ev.get("speaker_id", 0))
                    b64 = str(ev.get("audio") or "")
                    if not b64:
                        continue
                    try:
                        pcm = base64.b64decode(b64)
                    except ValueError:
                        continue
                    if not pcm:
                        continue
                    now_ms = time.monotonic() * 1000.0
                    buf = buffers.setdefault(spk, _SpeakerTurnBuf())
                    speaking = self.vad.is_speech(spk, pcm)
                    max_bytes = int(max(3.0, self.config.max_utterance_sec) * 16000 * 2)
                    if speaking:
                        if not buf.in_speech:
                            buf.in_speech = True
                        buf.last_speech_ms = now_ms
                        buf.pcm.extend(pcm)
                        if len(buf.pcm) >= max_bytes:
                            audio = bytes(buf.pcm)
                            buf.pcm.clear()
                            buf.in_speech = False
                            self.vad.reset_speaker(spk)
                            await _cancel_active()
                            _launch_turn(_execute_speech_turn(turn_gen, spk, audio))
                    elif buf.in_speech:
                        buf.pcm.extend(pcm)
                        if (now_ms - buf.last_speech_ms) >= self.config.silence_ms:
                            audio = bytes(buf.pcm)
                            buf.pcm.clear()
                            buf.in_speech = False
                            self.vad.reset_speaker(spk)
                            if len(audio) >= 6400:
                                await _cancel_active()
                                _launch_turn(_execute_speech_turn(turn_gen, spk, audio))
        finally:
            await _cancel_active()
            for fut in pending_tools.values():
                if not fut.done():
                    fut.cancel()
            pending_tools.clear()
            for t in list(bg_tasks):
                t.cancel()
            await conn.close()
