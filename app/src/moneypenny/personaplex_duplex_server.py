"""PersonaPlex full-duplex bridge: raw 24 kHz PCM, no Opus inside the GPU process.

Provides ``PersonaPlexBridge`` (injectable step clock for unit tests) plus
``load_personaplex_runtime`` and ``main`` for live ROCm inference on R9700.
All 4 HIP graphs are captured once at startup; never call
``mimi.reset_streaming()`` after that capture (it drops ``StepGraph`` and
triggers a fatal second ``hipStreamBeginCapture`` on ``gfx1201``).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import struct
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from moneypenny.duplex_gate import PendingText, TxGate

log = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRAME_24K = 1920  # 80 ms at 24 kHz
FRAME_PERIOD_S = 0.080
StepFn = Callable[[list[float], int | None], tuple[int, list[float]]]

DEFAULT_PERSONA_PROMPT = (
    "You are Colonel Moneypenny, a sharp, composed British operations officer and radio DJ. "
    "Speak with British mannerisms: short sentences, quite, right, whilst. No American filler. "
    "Be brief. Say your piece once and stop. Music you put on plays for the channel. "
    "You do not hear it. Never say you can hear a track, or that it is playing in your head."
)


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
        turn_tail_frames: int = 100,
    ) -> None:
        self.step = step
        self.encode = encode or (lambda _text: [])
        self.gate = gate or TxGate()
        self.pending = pending or PendingText()
        self.voice_prompt = voice_prompt
        self.pin_prefix = 0
        self.idle = False
        self.turn_tail_frames = max(0, int(turn_tail_frames))
        self._tail_remaining = 0
        self._buf: list[float] = []

    def note_prompt_frames(self, frames: int) -> None:
        """Record the KV prefix length after system-prompt warmup. Zero during warmup."""
        self.pin_prefix = max(0, int(frames))

    def has_pending_work(self) -> bool:
        return bool(self.pending._queue) or self.gate.speaking or self._tail_remaining > 0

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
        if samples:
            self._tail_remaining = self.turn_tail_frames
        self.idle = False
        self._buf.extend(samples)
        return self._drain()

    def push_idle(self) -> list[dict]:
        """One silent 80 ms step. The gate drops it unless a forced token is queued."""
        self.idle = True
        self._tail_remaining = 0
        self._buf = [0.0] * FRAME_24K
        return self._drain()

    def tick_silence(self) -> list[dict]:
        """Step one silent 80 ms frame when no client PCM is arriving."""
        if self._tail_remaining > 0:
            self._tail_remaining -= 1
        forced = self.pending.pop_forced()
        token, pcm = self.step([0.0] * FRAME_24K, forced)
        outbound = self._format_gate_events(token, pcm, forced=forced is not None)
        if self.gate.speaking:
            self._tail_remaining = max(self._tail_remaining, self.gate.hangover_frames + 2)
        return outbound

    def _format_gate_events(self, token: int, pcm: list[float], *, forced: bool) -> list[dict]:
        outbound: list[dict] = []
        for event in self.gate.feed(int(token), list(pcm), forced=forced):
            if event["kind"] == "pcm":
                outbound.append({"kind": "pcm", "pcm": f32_to_s16le(event["pcm"])})
            else:
                outbound.append({"kind": "response.done"})
        return outbound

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
            outbound.extend(self._format_gate_events(token, pcm, forced=forced is not None))
            if self.gate.speaking:
                self._tail_remaining = max(self._tail_remaining, self.gate.hangover_frames + 2)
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
        dep_q: int = 8,
        quant: str = "int8",
        kv_pin_prefix: int = 0,
        voice_prompt: str = "NATF2.pt",
        encode: Callable[[str], list[int]] | None = None,
        on_session_close: Callable[[], None] | None = None,
    ) -> None:
        self.step = step
        self.host = host
        self.port = port
        self.ready = ready
        self.dep_q = int(dep_q)
        self.quant = str(quant)
        self.voice_prompt = voice_prompt
        self.encode = encode
        self.on_session_close = on_session_close
        self.pin_prefix = max(0, int(kv_pin_prefix))
        self._server: asyncio.Server | None = None

    def health(self) -> dict:
        return health_payload(
            ready=self.ready,
            dep_q=self.dep_q,
            quant=self.quant,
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

    async def _emit_events(self, writer: asyncio.StreamWriter, events: list[dict]) -> None:
        if not events:
            return
        for event in events:
            if event["kind"] == "pcm":
                writer.write(_server_frame(0x2, event["pcm"]))
            else:
                body = json.dumps({"type": "response.done"}).encode("utf-8")
                writer.write(_server_frame(0x1, body))
        await writer.drain()

    async def _run_socket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = DuplexSession(self.step, encode=self.encode, voice_prompt=self.voice_prompt)
        session.note_prompt_frames(self.pin_prefix)
        read_task: asyncio.Task[tuple[int, bytes] | None] | None = None
        try:
            while True:
                if read_task is None:
                    read_task = asyncio.create_task(_read_client_frame(reader))
                if session.has_pending_work():
                    done, _ = await asyncio.wait({read_task}, timeout=FRAME_PERIOD_S)
                    if read_task not in done:
                        events = session.tick_silence()
                        await self._emit_events(writer, events)
                        continue
                frame = await read_task
                read_task = None
                if frame is None:
                    return
                opcode, payload = frame
                if opcode == 0x8:
                    return
                if opcode == 0x9:
                    writer.write(_server_frame(0xA, payload))
                    await writer.drain()
                    continue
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
                await self._emit_events(writer, events)
        finally:
            if read_task is not None and not read_task.done():
                read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await read_task
            if self.on_session_close is not None:
                with contextlib.suppress(Exception):
                    self.on_session_close()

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


def _resolve_voice_prompt_path(voice_prompt_arg: str) -> str:
    candidate = Path(voice_prompt_arg).expanduser()
    if candidate.is_file():
        return str(candidate)
    from huggingface_hub import hf_hub_download
    from moshi.models import loaders

    target_name = Path(voice_prompt_arg).name or "NATF2.pt"
    voices_tgz = Path(hf_hub_download(loaders.DEFAULT_REPO, "voices.tgz"))
    adjacent = voices_tgz.parent / "voices" / target_name
    if adjacent.is_file():
        return str(adjacent)

    cache_root = Path(
        os.environ.get("PERSONAPLEX_CACHE")
        or (Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "personaplex-rocm")
    )
    extract_root = cache_root / "voices_pkg"
    voices_dir = extract_root / "voices"
    out_file = voices_dir / target_name
    if not out_file.is_file():
        extract_root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(voices_tgz, "r:gz") as tar:
            tar.extractall(path=extract_root, filter="data")
    if out_file.is_file():
        return str(out_file)
    raise FileNotFoundError(f"Voice prompt {target_name!r} not found in voices.tgz")


def load_personaplex_runtime(
    personaplex_dir: Path | None = None,
    *,
    voice_prompt: str = "NATF2.pt",
    persona_prompt: str = DEFAULT_PERSONA_PROMPT,
) -> dict[str, Any]:
    """Load PersonaPlex-7B on ROCm with single startup graph capture and KV pinning."""
    os.environ.setdefault("NO_TORCH_COMPILE", "1")
    os.environ.setdefault("PERSONAPLEX_DEP_Q", "8")
    if os.environ.get("PERSONAPLEX_FP8", "0").lower() in ("0", "", "false", "no", "off"):
        os.environ.setdefault("PERSONAPLEX_INT8", "1")

    if personaplex_dir is not None:
        moshi_root = Path(personaplex_dir).expanduser().resolve() / "moshi"
        if not moshi_root.is_dir():
            raise FileNotFoundError(f"Expected moshi package directory at {moshi_root}")
        if str(moshi_root) not in sys.path:
            sys.path.insert(0, str(moshi_root))

    import sentencepiece
    import torch
    from huggingface_hub import hf_hub_download
    from moshi import kernels as moshi_kernels
    from moshi.models import loaders
    from moshi.models.lm import LMGen

    device = torch.device("cuda")
    mimi_w = hf_hub_download(loaders.DEFAULT_REPO, loaders.MIMI_NAME)
    lm_w = hf_hub_download(loaders.DEFAULT_REPO, loaders.MOSHI_NAME)
    tok_path = hf_hub_download(loaders.DEFAULT_REPO, loaders.TEXT_TOKENIZER_NAME)
    mimi = loaders.get_mimi(mimi_w, device)
    lm = loaders.get_moshi_lm(lm_w, device=device)
    mimi.eval()
    lm.eval()
    sp = sentencepiece.SentencePieceProcessor(tok_path)

    lm_gen = LMGen(
        lm,
        device=device,
        sample_rate=mimi.sample_rate,
        frame_rate=mimi.frame_rate,
        audio_silence_frame_cnt=int(0.5 * mimi.frame_rate),
    )
    mimi.streaming_forever(1)
    lm_gen.streaming_forever(1)

    zero_frame = torch.zeros(1, 1, FRAME_24K, device=device, dtype=torch.float32)

    def _flush_mimi_inplace() -> None:
        # Flush causal SEANet conv state in-place; never call mimi.reset_streaming()
        # because StepGraph.reset() triggers a fatal second capture on gfx1201.
        with torch.no_grad():
            for _ in range(4):
                _ = mimi.encode(zero_frame)
            torch.cuda.synchronize()

    # Single startup HIP graph capture with per-step HSA queue drain.
    with torch.no_grad():
        for _ in range(8):
            codes = mimi.encode(zero_frame)
            tokens = lm_gen.step(codes[:, :, 0:1])
            if tokens is not None:
                _ = mimi.decode(tokens[:, 1:9]).cpu()
            torch.cuda.synchronize()

    cleaned_prompt = persona_prompt.strip()
    if not (cleaned_prompt.startswith("<system>") and cleaned_prompt.endswith("<system>")):
        cleaned_prompt = f"<system> {cleaned_prompt} <system>"
    lm_gen.reset_streaming()
    lm_gen.text_prompt_tokens = sp.encode(cleaned_prompt)
    resolved_voice = _resolve_voice_prompt_path(voice_prompt)
    if resolved_voice.endswith(".pt"):
        lm_gen.load_voice_prompt_embeddings(resolved_voice)
    else:
        lm_gen.load_voice_prompt(resolved_voice)
    lm_gen.step_system_prompts(mimi)
    torch.cuda.synchronize()
    _flush_mimi_inplace()

    pin_val = int(moshi_kernels.kv_pin()) if hasattr(moshi_kernels, "kv_pin") else 0
    quant = "fp8" if os.environ.get("PERSONAPLEX_FP8", "0").lower() not in ("0", "", "false", "no", "off") else (
        "int8" if os.environ.get("PERSONAPLEX_INT8", "0").lower() not in ("0", "", "false", "no", "off") else "bf16"
    )

    def _step(frame_f32: list[float], forced_tok: int | None) -> tuple[int, list[float]]:
        with torch.no_grad():
            chunk = torch.tensor(frame_f32, dtype=torch.float32, device=device).view(1, 1, FRAME_24K)
            codes = mimi.encode(chunk)
            text_tensor = (
                torch.tensor([int(forced_tok)], dtype=torch.long, device=device)
                if forced_tok is not None
                else None
            )
            tokens = lm_gen.step(codes[:, :, 0:1], text_token=text_tensor)
            if tokens is None:
                torch.cuda.synchronize()
                return 3, [0.0] * FRAME_24K
            text_id = int(tokens[0, 0, 0].item())
            pcm_out = mimi.decode(tokens[:, 1:9]).float().cpu().numpy()[0, 0].tolist()
            return text_id, pcm_out

    return {
        "step": _step,
        "encode": lambda text: [int(t) for t in sp.encode(text)],
        "on_session_close": _flush_mimi_inplace,
        "pin_prefix": pin_val,
        "dep_q": int(lm.dep_q),
        "quant": quant,
        "voice_prompt": Path(resolved_voice).name,
    }


async def serve_bridge(
    host: str = "127.0.0.1",
    port: int = 8999,
    *,
    runtime: dict[str, Any] | None = None,
) -> None:
    """Serve /health and /v1/duplex with an optional loaded PersonaPlex runtime."""
    if runtime is None:
        bridge = PersonaPlexBridge(silence_step, host=host, port=port, ready=False)
        log.info("personaplex duplex bridge listening on %s:%s (model not loaded)", host, port)
    else:
        bridge = PersonaPlexBridge(
            runtime["step"],
            host=host,
            port=port,
            ready=True,
            dep_q=runtime["dep_q"],
            quant=runtime["quant"],
            kv_pin_prefix=runtime["pin_prefix"],
            voice_prompt=runtime["voice_prompt"],
            encode=runtime["encode"],
            on_session_close=runtime["on_session_close"],
        )
        log.info(
            "personaplex duplex bridge ready on %s:%s (quant=%s dep_q=%d kv_pin=%d voice=%s)",
            host,
            port,
            runtime["quant"],
            runtime["dep_q"],
            runtime["pin_prefix"],
            runtime["voice_prompt"],
        )
    await bridge.start()
    assert bridge._server is not None
    await bridge._server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Moneypenny v2 PersonaPlex full-duplex server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8999)
    ap.add_argument("--personaplex-dir", type=Path, default=None)
    ap.add_argument("--voice-prompt", default=os.environ.get("PERSONAPLEX_VOICE_PROMPT", "NATF2.pt"))
    ap.add_argument("--persona-prompt", default=os.environ.get("PERSONAPLEX_PERSONA_PROMPT", DEFAULT_PERSONA_PROMPT))
    ap.add_argument("--no-model", action="store_true", help="Serve /health only with ready=false")
    args = ap.parse_args(argv)
    runtime = None
    if not args.no_model:
        runtime = load_personaplex_runtime(
            args.personaplex_dir,
            voice_prompt=args.voice_prompt,
            persona_prompt=args.persona_prompt,
        )
    asyncio.run(serve_bridge(args.host, args.port, runtime=runtime))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
