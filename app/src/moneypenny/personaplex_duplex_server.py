"""PersonaPlex full-duplex bridge: raw 24 kHz PCM, no Opus inside the GPU process.

The 80 ms model step is injected. This module does not import torch and does not
load weights. ``ready`` stays false until a caller attaches a real step that has
finished its single startup graph capture. Do not call ``mimi.reset_streaming()``
after that capture.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import struct
from collections.abc import Callable

from moneypenny.duplex_gate import PendingText, TxGate

log = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRAME_24K = 1920  # 80 ms at 24 kHz
StepFn = Callable[[list[float], int | None], tuple[int, list[float]]]


def health_payload(
    *,
    ready: bool,
    dep_q: int = 8,
    quant: str = "int8",
    kv_pin_prefix: int = 0,
    voice_prompt: str = "NATF2.pt",
) -> dict:
    return {
        "status": "ok",
        "protocol": "moneypenny-duplex-v1",
        "backend": "personaplex-7b",
        "dep_q": dep_q,
        "quant": quant,
        "kv_pin_prefix": kv_pin_prefix,
        "voice_prompt": voice_prompt,
        "ready": ready,
    }


def s16le_to_f32(pcm: bytes) -> list[float]:
    if len(pcm) % 2:
        pcm = pcm[:-1]
    return [int.from_bytes(pcm[i : i + 2], "little", signed=True) / 32768.0 for i in range(0, len(pcm), 2)]


def f32_to_s16le(samples: list[float]) -> bytes:
    out = bytearray()
    for sample in samples:
        value = int(round(max(-1.0, min(1.0, float(sample))) * 32767.0))
        value = max(-32768, min(32767, value))
        out += int(value).to_bytes(2, "little", signed=True)
    return bytes(out)


def resample_16k_to_24k(samples: list[float]) -> list[float]:
    """3:2 linear resample. 1280 samples at 16 kHz become one 1920-sample frame."""
    count = len(samples)
    if count == 0:
        return []
    out_n = count * 3 // 2
    out: list[float] = []
    last = count - 1
    for index in range(out_n):
        src = index * 2 / 3
        i0 = int(src)
        frac = src - i0
        s0 = samples[i0 if i0 <= last else last]
        s1 = samples[i0 + 1 if i0 + 1 <= last else last]
        out.append(s0 + (s1 - s0) * frac)
    return out


class DuplexSession:
    """One socket's PCM clock, teacher-force queue, and TX gate."""

    def __init__(
        self,
        step: StepFn,
        *,
        encode: Callable[[str], list[int]] | None = None,
        gate: TxGate | None = None,
        pending: PendingText | None = None,
        voice_prompt: str = "NATF2.pt",
    ) -> None:
        self.step = step
        self.encode = encode or (lambda _text: [])
        self.gate = gate or TxGate()
        self.pending = pending or PendingText()
        self.voice_prompt = voice_prompt
        self.pin_prefix = 0
        self.idle = False
        self._buf: list[float] = []

    def note_prompt_frames(self, frames: int) -> None:
        """Record the KV prefix length after system-prompt warmup. Zero during warmup."""
        self.pin_prefix = max(0, int(frames))

    def handle_json(self, message: dict) -> list[dict]:
        kind = str(message.get("type") or "")
        if kind == "session.update":
            prompt = str(message.get("voice_prompt") or "").strip()
            if prompt:
                self.voice_prompt = prompt
            self.pin_prefix = 0
            return []
        if kind == "input_text":
            text = str(message.get("text") or "").strip()
            if text:
                self.pending.push_phrase(self.encode(" " + text))
            return []
        if kind == "inject_tool_answer":
            filler = str(message.get("filler") or "").strip()
            text = str(message.get("text") or "").strip()
            if filler:
                self.pending.clear()
                self.pending.push_phrase(self.encode(" " + filler))
            if text:
                self.pending.push_phrase(self.encode(" " + text))
            return []
        if kind == "response.cancel":
            self.pending.clear()
            return []
        if kind == "idle_silence":
            return self.push_idle()
        if kind == "input_audio_buffer.append":
            raw = message.get("audio") or ""
            try:
                rate = int(message.get("sample_rate") or 24000)
            except (TypeError, ValueError):
                return []
            try:
                pcm = base64.b64decode(raw)
            except (ValueError, TypeError):
                return []
            return self.push_pcm(pcm, rate)
        return []

    def push_pcm(self, pcm: bytes, sample_rate: int) -> list[dict]:
        if sample_rate not in (16000, 24000):
            return []
        samples = s16le_to_f32(pcm)
        if sample_rate == 16000:
            samples = resample_16k_to_24k(samples)
        self.idle = False
        self._buf.extend(samples)
        return self._drain()

    def push_idle(self) -> list[dict]:
        """One silent 80 ms step. The gate drops it unless a forced token is queued."""
        self.idle = True
        self._buf = [0.0] * FRAME_24K
        return self._drain()

    def _drain(self) -> list[dict]:
        outbound: list[dict] = []
        while len(self._buf) >= FRAME_24K:
            frame = self._buf[:FRAME_24K]
            del self._buf[:FRAME_24K]
            forced = self.pending.pop_forced()
            if self.idle and forced is None:
                token, pcm = self.step([0.0] * FRAME_24K, None)
            else:
                token, pcm = self.step(frame, forced)
            for event in self.gate.feed(int(token), list(pcm), forced=forced is not None):
                if event["kind"] == "pcm":
                    outbound.append({"kind": "pcm", "pcm": f32_to_s16le(event["pcm"])})
                else:
                    outbound.append({"kind": "response.done"})
        return outbound


def _server_frame(opcode: int, data: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    size = len(data)
    if size < 126:
        header.append(size)
    elif size < 65536:
        header.append(126)
        header.extend(struct.pack(">H", size))
    else:
        header.append(127)
        header.extend(struct.pack(">Q", size))
    return bytes(header) + data


async def _read_client_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    try:
        head = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", await reader.readexactly(8))[0]
    mask = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked:
        payload = bytes(byte ^ mask[index & 3] for index, byte in enumerate(payload))
    return opcode, payload


class PersonaPlexBridge:
    """Loopback HTTP/WebSocket front for one injected step function."""

    def __init__(
        self,
        step: StepFn,
        *,
        host: str = "127.0.0.1",
        port: int = 8999,
        ready: bool = False,
        voice_prompt: str = "NATF2.pt",
        encode: Callable[[str], list[int]] | None = None,
    ) -> None:
        self.step = step
        self.host = host
        self.port = port
        self.ready = ready
        self.voice_prompt = voice_prompt
        self.encode = encode
        self.pin_prefix = 0
        self._server: asyncio.Server | None = None

    def health(self) -> dict:
        return health_payload(
            ready=self.ready,
            kv_pin_prefix=self.pin_prefix,
            voice_prompt=self.voice_prompt,
        )

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        sock = self._server.sockets[0]
        return int(sock.getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._dispatch(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, ConnectionResetError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _dispatch(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await asyncio.wait_for(reader.readline(), timeout=5.0)
        parts = request.decode("latin1").strip().split()
        if len(parts) < 2:
            await self._send_http(writer, "400 Bad Request", b"Bad Request")
            return
        method, path = parts[0], parts[1].split("?", 1)[0]
        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("latin1").strip()
            if ":" in decoded:
                key, value = decoded.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if method == "GET" and path == "/health":
            body = json.dumps(self.health()).encode("utf-8")
            await self._send_http(writer, "200 OK", body, "application/json")
            return
        if method != "GET" or path != "/v1/duplex":
            await self._send_http(writer, "404 Not Found", b"Not Found")
            return
        ws_key = headers.get("sec-websocket-key", "")
        if not ws_key:
            await self._send_http(writer, "400 Bad Request", b"Missing Sec-WebSocket-Key")
            return
        accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii"), usedforsecurity=False).digest()
        ).decode("ascii")
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()
        await self._run_socket(reader, writer)

    async def _run_socket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = DuplexSession(self.step, encode=self.encode, voice_prompt=self.voice_prompt)
        while True:
            frame = await _read_client_frame(reader)
            if frame is None:
                return
            opcode, payload = frame
            if opcode == 0x8:
                return
            if opcode == 0x2:
                events = session.push_pcm(payload, 24000)
            elif opcode == 0x1:
                try:
                    message = json.loads(payload.decode("utf-8"))
                except json.JSONDecodeError:
                    continue
                events = session.handle_json(message)
            else:
                continue
            self.pin_prefix = session.pin_prefix
            for event in events:
                if event["kind"] == "pcm":
                    writer.write(_server_frame(0x2, event["pcm"]))
                else:
                    body = json.dumps({"type": "response.done"}).encode("utf-8")
                    writer.write(_server_frame(0x1, body))
            await writer.drain()

    async def _send_http(
        self,
        writer: asyncio.StreamWriter,
        status: str,
        body: bytes,
        content_type: str = "text/plain",
    ) -> None:
        writer.write(
            (
                f"HTTP/1.1 {status}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            + body
        )
        await writer.drain()


def silence_step(_frame: list[float], _forced: int | None) -> tuple[int, list[float]]:
    """Placeholder clock used when the HIP model is not attached. Gate drops it."""
    return 3, [0.0] * FRAME_24K


async def serve_bridge(host: str = "127.0.0.1", port: int = 8999) -> None:
    """Serve /health. The model step is not loaded here; ready stays false."""
    bridge = PersonaPlexBridge(silence_step, host=host, port=port, ready=False)
    bound = await bridge.start()
    log.info("personaplex duplex bridge listening on %s:%s (model not loaded)", host, bound)
    assert bridge._server is not None
    await bridge._server.serve_forever()
