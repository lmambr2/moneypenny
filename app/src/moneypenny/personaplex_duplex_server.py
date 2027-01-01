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
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from moneypenny.duplex_gate import PendingText, TxGate

log = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRAME_24K = 1920  # 80 ms at 24 kHz
FRAME_PERIOD_S = 0.080
# A late 20 ms packet is not a pause. Don't step a zero frame until the
# client has actually been quiet for three frames.
QUIET_BEFORE_SILENCE_S = 0.240
# Runaway safety ceiling (20 s at 80 ms/frame). Normal replies end cleanly
# via TxGate hangover -> response.done, which zeroes the tail immediately.
MAX_TURN_PCM_FRAMES = 250
# Cap queued client audio in paced mode (480 ms) so bursts never build lag.
MAX_BUFFERED_FRAMES = 6
StepFn = Callable[[list[float], int | None], tuple[int, list[float]]]


def frame_wait(step_started: float, now: float, period: float = FRAME_PERIOD_S) -> float:
    """Seconds until the next step is due.

    The GPU step has to fit inside the frame. Waiting a full frame and then
    stepping plays the reply slower than realtime: the live run did 19 frames
    in 2.1 s, about 108 ms for each 80 ms of her audio.
    """
    return max(0.0, step_started + period - now)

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


def resample_16k_to_24k(samples: list[float], prev: float | None = None) -> list[float]:
    """3:2 linear resample. 1280 samples at 16 kHz become one 1920-sample frame.

    Passing ``prev`` (the final 16 kHz sample of the preceding chunk) maintains
    continuous interpolation across 20 ms packet boundaries.
    """
    count = len(samples)
    if count == 0:
        return []
    out_n = count * 3 // 2
    out: list[float] = []
    if prev is not None:
        ext = [float(prev), *samples]
        for index in range(out_n):
            src = index * 2 / 3
            i0 = int(src)
            frac = src - i0
            out.append(ext[i0] + (ext[i0 + 1] - ext[i0]) * frac)
        return out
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
        encode_pieces: Callable[[str], list[tuple[int, str]]] | None = None,
        gate: TxGate | None = None,
        pending: PendingText | None = None,
        voice_prompt: str = "NATF2.pt",
        turn_tail_frames: int = 15,
        max_turn_pcm_frames: int = MAX_TURN_PCM_FRAMES,
        on_reset: Callable[[], None] | None = None,
    ) -> None:
        self.step = step
        self.encode = encode or (lambda _text: [])
        self.encode_pieces = encode_pieces
        self.gate = gate or TxGate()
        self.pending = pending or PendingText()
        self.voice_prompt = voice_prompt
        self.pin_prefix = 0
        self.idle = False
        self.turn_tail_frames = max(0, int(turn_tail_frames))
        self.max_turn_pcm_frames = max(1, int(max_turn_pcm_frames))
        self.on_reset = on_reset
        self._tail_remaining = 0
        self._turn_pcm = 0
        self._turn_closed = False
        self._done_sent = False
        self._heard_while_closed = False
        self._buf: list[float] = []
        self._resample_prev: float | None = None
        self._last_pcm_at: float | None = None
        self._last_steps = 0
        self._generation = 0
        self._clock = os.environ.get("PERSONAPLEX_CLOCK") == "1"
        now = time.perf_counter()
        self._clk_t0 = now
        self._clk_last_report = now
        self._clk_last_audio: float | None = None
        self._clk_gaps: list[float] = []
        self._clk_sizes: list[int] = []
        self._clk_steps: list[int] = []
        self._clk_msgs = 0
        self._clk_silence = 0
        self._clk_model = 0
        self._clk_out = 0

    def note_prompt_frames(self, frames: int) -> None:
        """Record the KV prefix length after system-prompt warmup. Zero during warmup."""
        self.pin_prefix = max(0, int(frames))

    def has_pending_work(self) -> bool:
        if self.pending.has_tokens():
            return True
        if self._turn_closed:
            return self._heard_while_closed
        return self.gate.speaking or self._tail_remaining > 0 or len(self._buf) > 0

    def next_step_wait(self, step_started: float, now: float) -> float:
        """Seconds until the next step, holding off mid-word zero padding while packets arrive."""
        wait_s = frame_wait(step_started, now)
        if (
            len(self._buf) < FRAME_24K
            and not self.pending.has_tokens()
            and not self.gate.speaking
            and self._last_pcm_at is not None
        ):
            quiet_rem = (self._last_pcm_at + QUIET_BEFORE_SILENCE_S) - now
            if quiet_rem > 0:
                wait_s = max(wait_s, quiet_rem)
        return wait_s

    def _queue_spoken_text(self, text: str) -> None:
        if self.encode_pieces is not None:
            self.pending.push_paced_pieces(self.encode_pieces(" " + text))
        else:
            self.pending.push_phrase(self.encode(" " + text))

    def reset_conversation(self, *, run_hook: bool = True) -> list[dict]:
        """Clear pending audio/text and rewind the runtime KV cache to the pinned prompt."""
        outbound = self._close_turn()
        self._buf.clear()
        self._resample_prev = None
        self.pending.clear()
        self._turn_closed = False
        self._done_sent = False
        self._last_steps = 0
        if run_hook and self.on_reset is not None:
            self.on_reset()
        return outbound

    def _arm_turn(self) -> None:
        self._turn_pcm = 0
        self._turn_closed = False
        self._done_sent = False
        self._heard_while_closed = False

    def _close_turn(self) -> list[dict]:
        """Stop stepping and invalidate in-flight GPU work. One response.done if she had the floor."""
        was_talking = self.gate.speaking or self._turn_pcm > 0
        self._generation += 1
        self._tail_remaining = 0
        self.gate.speaking = False
        self.gate.silent_streak = 0
        self._turn_closed = True
        self._heard_while_closed = False
        if was_talking and not self._done_sent:
            self._done_sent = True
            return [{"kind": "response.done"}]
        return []

    def _hold_open(self) -> None:
        """Keep a short tail while she is mid-phrase. Never past the cap unless forced text remains."""
        if self._turn_closed or (self._turn_pcm >= self.max_turn_pcm_frames and not self.pending.has_tokens()):
            return
        if self.gate.speaking:
            self._tail_remaining = max(self._tail_remaining, self.gate.hangover_frames + 2)

    def _note_clock(self, kind: str, nbytes: int, steps: int, out_pcm: int) -> None:
        """Windowed arrival clock. PERSONAPLEX_CLOCK=1 only. Does not step the model."""
        if not self._clock:
            return
        now = time.perf_counter()
        if kind == "audio":
            if self._clk_last_audio is not None:
                self._clk_gaps.append((now - self._clk_last_audio) * 1000.0)
            self._clk_last_audio = now
            self._clk_sizes.append(nbytes)
            self._clk_steps.append(steps)
            self._clk_msgs += 1
            self._clk_model += steps
            self._clk_out += out_pcm
        elif kind == "silence":
            self._clk_silence += 1
            self._clk_model += steps
            self._clk_out += out_pcm
        if now - self._clk_last_report < 2.0:
            return
        window_ms = (now - self._clk_last_report) * 1000.0

        def pct(xs: list[float] | list[int], p: float) -> float:
            if not xs:
                return -1.0
            ordered = sorted(xs)
            index = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
            return float(ordered[index])

        print(
            "personaplex clock "
            f"wall={now - self._clk_t0:.1f}s window={window_ms:.0f}ms "
            f"msgs={self._clk_msgs} gap_p50={pct(self._clk_gaps, 50):.1f} "
            f"gap_p95={pct(self._clk_gaps, 95):.1f} gap_max={pct(self._clk_gaps, 100):.1f} "
            f"bytes_p50={pct(self._clk_sizes, 50):.0f} steps_max={max(self._clk_steps) if self._clk_steps else 0} "
            f"silence={self._clk_silence} model_frames={self._clk_model} out_pcm={self._clk_out} "
            f"model_ms={self._clk_model * 80}",
            flush=True,
        )
        self._clk_last_report = now
        self._clk_gaps.clear()
        self._clk_sizes.clear()
        self._clk_steps.clear()
        self._clk_msgs = 0
        self._clk_silence = 0
        self._clk_model = 0
        self._clk_out = 0

    def handle_json(self, message: dict, *, defer_reset: bool = False) -> list[dict]:
        kind = str(message.get("type") or "")
        if kind == "session.update":
            prompt = str(message.get("voice_prompt") or "").strip()
            if prompt:
                self.voice_prompt = prompt
            self.pin_prefix = 0
            return []
        if kind == "session.reset":
            return self.reset_conversation(run_hook=not defer_reset)
        if kind == "input_text":
            text = str(message.get("text") or "").strip()
            if text:
                self._arm_turn()
                self._queue_spoken_text(text)
            return []
        if kind == "inject_tool_answer":
            filler = str(message.get("filler") or "").strip()
            text = str(message.get("text") or "").strip()
            if filler or text:
                self._buf.clear()
                self._resample_prev = None
                self.pending.clear()
                self._generation += 1
                if not defer_reset and self.on_reset is not None:
                    self.on_reset()
                self._arm_turn()
            if filler:
                self._queue_spoken_text(filler)
            if text:
                self._queue_spoken_text(text)
            return []
        if kind == "response.cancel":
            self.pending.clear()
            return self._close_turn()
        if kind == "idle_silence":
            outbound = self.reset_conversation(run_hook=not defer_reset)
            self.idle = True
            return outbound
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

    def buffer_pcm(self, pcm: bytes, sample_rate: int, *, cap_frames: int = MAX_BUFFERED_FRAMES) -> bool:
        """Ingest client PCM without stepping the model (used by the paced async bridge)."""
        if sample_rate not in (16000, 24000):
            return False
        samples = s16le_to_f32(pcm)
        if sample_rate == 16000 and samples:
            last_raw = samples[-1]
            samples = resample_16k_to_24k(samples, prev=self._resample_prev)
            self._resample_prev = last_raw
        if samples:
            if self._turn_closed:
                # Same burst we just cut: hear it, but do not start another
                # reply until she has had a real pause.
                if self._quiet_too_short():
                    self._heard_while_closed = True
                    self._tail_remaining = 0
                else:
                    self._arm_turn()
                    self._tail_remaining = self.turn_tail_frames
            else:
                self._tail_remaining = self.turn_tail_frames
            self._last_pcm_at = time.perf_counter()
        self.idle = False
        self._buf.extend(samples)
        max_samples = max(1, int(cap_frames)) * FRAME_24K
        if len(self._buf) > max_samples:
            # Drop oldest complete frames so bursts cannot accumulate lag.
            overflow = len(self._buf) - max_samples
            drop_frames = (overflow + FRAME_24K - 1) // FRAME_24K
            del self._buf[: drop_frames * FRAME_24K]
        return True

    def push_pcm(self, pcm: bytes, sample_rate: int) -> list[dict]:
        if not self.buffer_pcm(pcm, sample_rate, cap_frames=MAX_TURN_PCM_FRAMES):
            return []
        events = self._drain()
        self._note_clock(
            "audio",
            len(pcm),
            self._last_steps,
            sum(1 for event in events if event["kind"] == "pcm"),
        )
        return events

    def push_idle(self) -> list[dict]:
        """One silent 80 ms step. The gate drops it unless a forced token is queued."""
        self.idle = True
        self._tail_remaining = 0
        self._resample_prev = None
        self._buf = [0.0] * FRAME_24K
        events = self._drain()
        self._note_clock(
            "silence",
            0,
            self._last_steps,
            sum(1 for event in events if event["kind"] == "pcm"),
        )
        return events

    def prepare_step_due(self) -> tuple[list[float], int | None, str] | None:
        """Pop one 80 ms frame (or silence) for off-loop GPU execution, or None if not due."""
        if self._turn_closed and not self.pending.has_tokens():
            if self._heard_while_closed and not self._quiet_too_short():
                self._heard_while_closed = False
                self._arm_turn()
                self._tail_remaining = self.turn_tail_frames
            else:
                return None
        if not self._buf:
            if self._quiet_too_short() and not self.pending.has_tokens() and not self.gate.speaking:
                return None
            if self._tail_remaining > 0:
                self._tail_remaining -= 1
            forced = self.pending.pop_forced()
            return [0.0] * FRAME_24K, forced, "silence"
        if len(self._buf) < FRAME_24K:
            if self._quiet_too_short() and not self.pending.has_tokens() and not self.gate.speaking:
                return None
            self._buf.extend([0.0] * (FRAME_24K - len(self._buf)))
        frame = self._buf[:FRAME_24K]
        del self._buf[:FRAME_24K]
        if self._tail_remaining > 0:
            self._tail_remaining -= 1
        forced = self.pending.pop_forced()
        return frame, forced, "audio"

    def apply_step_result(
        self,
        token: int,
        pcm: list[float],
        *,
        forced: int | None,
        kind: str,
    ) -> list[dict]:
        """Run the TX gate and clock metrics after an off-loop GPU step finishes."""
        self._last_steps = 1
        outbound = self._format_gate_events(token, pcm, forced=forced not in (None, 3))
        self._hold_open()
        self._note_clock(
            kind,
            FRAME_24K * 2 if kind == "audio" else 0,
            1,
            sum(1 for event in outbound if event["kind"] == "pcm"),
        )
        return outbound

    def step_due(self) -> list[dict]:
        """One 80 ms step. Buffered client audio wins over a zero frame.

        The socket timeout used to call ``tick_silence`` while a partial
        frame of real speech was still in ``_buf``. The model then heard
        silence ahead of the words, which is the leftover lag once the GPU
        step itself is under the 80 ms budget.
        """
        if self._turn_closed and not self.pending.has_tokens():
            if self._heard_while_closed and not self._quiet_too_short():
                self._heard_while_closed = False
                self._arm_turn()
                self._tail_remaining = self.turn_tail_frames
            else:
                return []
        if not self._buf:
            # Forced text still has to step. A short hole in the 20 ms
            # packet stream does not: that zero frame is what the model
            # hears instead of the next word.
            if self._quiet_too_short() and not self.pending.has_tokens() and not self.gate.speaking:
                return []
            return self.tick_silence()
        if len(self._buf) < FRAME_24K:
            self._buf.extend([0.0] * (FRAME_24K - len(self._buf)))
        frame = self._buf[:FRAME_24K]
        del self._buf[:FRAME_24K]
        self._last_steps = 1
        if self._tail_remaining > 0:
            self._tail_remaining -= 1
        forced = self.pending.pop_forced()
        token, pcm = self.step(frame, forced)
        outbound = self._format_gate_events(token, pcm, forced=forced not in (None, 3))
        self._hold_open()
        self._note_clock(
            "audio",
            FRAME_24K * 2,
            1,
            sum(1 for event in outbound if event["kind"] == "pcm"),
        )
        return outbound

    def _quiet_too_short(self) -> bool:
        if self._last_pcm_at is None:
            return False
        return (time.perf_counter() - self._last_pcm_at) < QUIET_BEFORE_SILENCE_S

    def tick_silence(self) -> list[dict]:
        """Step one silent 80 ms frame when no client PCM is buffered."""
        if self._tail_remaining > 0:
            self._tail_remaining -= 1
        forced = self.pending.pop_forced()
        token, pcm = self.step([0.0] * FRAME_24K, forced)
        outbound = self._format_gate_events(token, pcm, forced=forced not in (None, 3))
        self._hold_open()
        self._note_clock(
            "silence",
            0,
            1,
            sum(1 for event in outbound if event["kind"] == "pcm"),
        )
        return outbound

    def _format_gate_events(self, token: int, pcm: list[float], *, forced: bool) -> list[dict]:
        outbound: list[dict] = []
        saw_done = False
        for event in self.gate.feed(int(token), list(pcm), forced=forced):
            if event["kind"] == "pcm":
                if self._turn_closed or (
                    self._turn_pcm >= self.max_turn_pcm_frames and not self.pending.has_tokens()
                ):
                    continue
                self._turn_pcm += 1
                outbound.append({"kind": "pcm", "pcm": f32_to_s16le(event["pcm"])})
            else:
                outbound.append({"kind": "response.done"})
                saw_done = True
        if saw_done:
            self._tail_remaining = 0
            self._turn_pcm = 0
            self._done_sent = True
        elif self._turn_pcm >= self.max_turn_pcm_frames and not self.pending.has_tokens():
            outbound.extend(self._close_turn())
        return outbound

    def _drain(self) -> list[dict]:
        outbound: list[dict] = []
        steps = 0
        while len(self._buf) >= FRAME_24K:
            frame = self._buf[:FRAME_24K]
            del self._buf[:FRAME_24K]
            steps += 1
            forced = self.pending.pop_forced()
            if self.idle and forced is None:
                token, pcm = self.step([0.0] * FRAME_24K, None)
            else:
                token, pcm = self.step(frame, forced)
            outbound.extend(self._format_gate_events(token, pcm, forced=forced not in (None, 3)))
            self._hold_open()
        self._last_steps = steps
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
        encode_pieces: Callable[[str], list[tuple[int, str]]] | None = None,
        on_reset: Callable[[], None] | None = None,
        on_session_close: Callable[[], None] | None = None,
        max_turn_pcm_frames: int = MAX_TURN_PCM_FRAMES,
        executor: ThreadPoolExecutor | None = None,
        owns_executor: bool | None = None,
    ) -> None:
        self.step = step
        self.host = host
        self.port = port
        self.ready = ready
        self.dep_q = int(dep_q)
        self.quant = str(quant)
        self.voice_prompt = voice_prompt
        self.encode = encode
        self.encode_pieces = encode_pieces
        self.on_reset = on_reset
        self.on_session_close = on_session_close
        self.max_turn_pcm_frames = max(1, int(max_turn_pcm_frames))
        self.pin_prefix = max(0, int(kv_pin_prefix))
        self._server: asyncio.Server | None = None
        if executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="personaplex-gpu")
            self._owns_executor = True
        else:
            self._executor = executor
            self._owns_executor = True if owns_executor is None else bool(owns_executor)
        self._socket_lock = asyncio.Lock()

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
        if self._owns_executor:
            self._executor.shutdown(wait=True, cancel_futures=False)

    async def _run_gpu(self, fn: Callable[..., Any], *args: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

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
        async with self._socket_lock:
            session = DuplexSession(
                self.step,
                encode=self.encode,
                encode_pieces=self.encode_pieces,
                voice_prompt=self.voice_prompt,
                max_turn_pcm_frames=self.max_turn_pcm_frames,
                on_reset=self.on_reset,
            )
            session.note_prompt_frames(self.pin_prefix)
            writer_lock = asyncio.Lock()
            work_event = asyncio.Event()
            pending_gpu_resets = 0
            closed = False
            # Deadline is when the step *starts*, so its GPU time is inside the
            # 80 ms frame instead of added on after the wait.
            step_started: float | None = None

            async def _emit_locked(events: list[dict]) -> None:
                if not events:
                    return
                async with writer_lock:
                    await self._emit_events(writer, events)

            async def _pacer() -> None:
                nonlocal step_started, pending_gpu_resets
                while not closed:
                    if pending_gpu_resets > 0:
                        pending_gpu_resets = 0
                        if self.on_reset is not None:
                            await self._run_gpu(self.on_reset)
                        step_started = None
                        continue

                    if not session.has_pending_work():
                        step_started = None
                        work_event.clear()
                        if session._clock:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(work_event.wait(), timeout=2.0)
                            if not work_event.is_set() and not closed:
                                session._note_clock("heartbeat", 0, 0, 0)
                        else:
                            await work_event.wait()
                        continue

                    now = time.perf_counter()
                    wait_s = 0.0 if step_started is None else session.next_step_wait(step_started, now)
                    if wait_s > 0.0:
                        work_event.clear()
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(work_event.wait(), timeout=wait_s)
                        continue

                    prepared = session.prepare_step_due()
                    if prepared is None:
                        rem = session.next_step_wait(step_started or now, time.perf_counter())
                        work_event.clear()
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(work_event.wait(), timeout=max(0.005, rem))
                        continue

                    frame, forced, kind = prepared
                    gen = session._generation
                    step_started = time.perf_counter()
                    token, pcm = await self._run_gpu(self.step, frame, forced)
                    if closed or session._generation != gen:
                        continue
                    events = session.apply_step_result(token, pcm, forced=forced, kind=kind)
                    self.pin_prefix = session.pin_prefix
                    await _emit_locked(events)

            pacer_task = asyncio.create_task(_pacer())
            try:
                while True:
                    frame = await _read_client_frame(reader)
                    if frame is None:
                        return
                    opcode, payload = frame
                    if opcode == 0x8:
                        return
                    if opcode == 0x9:
                        async with writer_lock:
                            writer.write(_server_frame(0xA, payload))
                            await writer.drain()
                        continue
                    if opcode == 0x2:
                        if session.buffer_pcm(payload, 24000):
                            work_event.set()
                        continue
                    if opcode != 0x1:
                        continue
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue
                    kind = str(message.get("type") or "")
                    if kind == "input_audio_buffer.append":
                        raw = message.get("audio") or ""
                        try:
                            rate = int(message.get("sample_rate") or 24000)
                            pcm = base64.b64decode(raw)
                        except (TypeError, ValueError):
                            continue
                        if session.buffer_pcm(pcm, rate):
                            work_event.set()
                        continue
                    needs_reset = kind in ("session.reset", "idle_silence") or (
                        kind == "inject_tool_answer"
                        and bool(
                            str(message.get("filler") or "").strip()
                            or str(message.get("text") or "").strip()
                        )
                    )
                    events = session.handle_json(message, defer_reset=True)
                    self.pin_prefix = session.pin_prefix
                    await _emit_locked(events)
                    if needs_reset:
                        pending_gpu_resets += 1
                        work_event.set()
                    elif session.has_pending_work():
                        work_event.set()
            finally:
                closed = True
                work_event.set()
                pacer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pacer_task
                if self.on_session_close is not None:
                    with contextlib.suppress(Exception):
                        await self._run_gpu(self.on_session_close)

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
    from moshi.utils.compile import no_cuda_graph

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
    # graphed_embeddings replay dies in libhsa during the voice prompt on
    # gfx1201. The per-frame graphs stay on; that prompt path runs eager.
    embed_graph = getattr(getattr(lm_gen, "_streaming_state", None), "graphed_embeddings", None)
    if embed_graph is not None:
        embed_graph.disable = True
        print("personaplex embeddings graph disabled", flush=True)
    else:
        print("personaplex embeddings graph NOT FOUND", flush=True)

    zero_frame = torch.zeros(1, 1, FRAME_24K, device=device, dtype=torch.float32)

    def _flush_mimi_inplace() -> None:
        # Flush both causal SEANet encode and decode state in-place; never call
        # mimi.reset_streaming() because StepGraph.reset() triggers a fatal
        # second hipStreamBeginCapture on gfx1201.
        with torch.no_grad():
            for _ in range(4):
                silence_codes = mimi.encode(zero_frame)
                _ = mimi.decode(silence_codes[:, :8, 0:1])
            torch.cuda.synchronize()

    cleaned_prompt = persona_prompt.strip()
    if not (cleaned_prompt.startswith("<system>") and cleaned_prompt.endswith("<system>")):
        cleaned_prompt = f"<system> {cleaned_prompt} <system>"
    # step_embeddings SIGSEGVs in sampling if any HIP graph has already replayed.
    # Load the voice prompt eagerly first, then capture the per-frame graphs.
    lm_gen.reset_streaming()
    lm_gen.text_prompt_tokens = sp.encode(cleaned_prompt)
    resolved_voice = _resolve_voice_prompt_path(voice_prompt)
    if resolved_voice.endswith(".pt"):
        lm_gen.load_voice_prompt_embeddings(resolved_voice)
    else:
        lm_gen.load_voice_prompt(resolved_voice)
    print("personaplex system prompts start", flush=True)
    with no_cuda_graph(), torch.no_grad():
        lm_gen.step_system_prompts(mimi)
    torch.cuda.synchronize()
    print("personaplex system prompts done", flush=True)

    # Snapshot the pinned post-prompt state before capturing per-frame HIP graphs.
    # Restoring in-place keeps tensor pointers fixed (zero second capture on gfx1201)
    # and wipes the 8 graph-capture warmup steps as well as ended/canceled turns.
    pin_val = int(moshi_kernels.kv_pin()) if hasattr(moshi_kernels, "kv_pin") else 0
    lm_state = lm_gen._streaming_state
    assert lm_state is not None
    saved_lm_offset = int(lm_state.offset)
    saved_lm_cache = lm_state.cache.clone()
    saved_lm_provided = lm_state.provided.clone()
    saved_transformer_states: list[tuple[Any, int | None, int | None, int | None]] = []
    for mod in lm.transformer.modules():
        st = getattr(mod, "_streaming_state", None)
        if st is None:
            continue
        kv_end = int(st.kv_cache.end_offset.item()) if hasattr(st, "kv_cache") else None
        st_off = (
            int(st.offset.item())
            if hasattr(st, "offset") and isinstance(st.offset, torch.Tensor)
            else None
        )
        st_off_cpu = getattr(st, "offset_cpu", None)
        saved_cpu = int(st_off_cpu) if isinstance(st_off_cpu, int) else None
        if kv_end is not None or st_off is not None or saved_cpu is not None:
            saved_transformer_states.append((st, kv_end, st_off, saved_cpu))

    def _reset_to_pinned_prompt() -> None:
        with torch.no_grad():
            if hasattr(moshi_kernels, "set_kv_pin"):
                moshi_kernels.set_kv_pin(pin_val)
            lm_state.offset = saved_lm_offset
            lm_state.cache.copy_(saved_lm_cache)
            lm_state.provided.copy_(saved_lm_provided)
            for st, kv_end, st_off, saved_cpu in saved_transformer_states:
                if kv_end is not None:
                    st.kv_cache.end_offset.fill_(kv_end)
                if st_off is not None:
                    st.offset.fill_(st_off)
                if saved_cpu is not None:
                    st.offset_cpu = saved_cpu
        _flush_mimi_inplace()

    # Single startup HIP graph capture with per-step HSA queue drain.
    # Frames 0-2 cover capture; 3-7 are the steady graphed step.
    step_ms: list[float] = []
    with torch.no_grad():
        for i in range(8):
            torch.cuda.synchronize()
            started = time.perf_counter()
            codes = mimi.encode(zero_frame)
            tokens = lm_gen.step(codes[:, :, 0:1])
            if tokens is not None:
                _ = mimi.decode(tokens[:, 1:9]).cpu()
            torch.cuda.synchronize()
            if i >= 3:
                step_ms.append((time.perf_counter() - started) * 1000.0)
    step_ms.sort()
    print(
        f"personaplex graphed frame median {step_ms[len(step_ms) // 2]:.1f} ms (budget 80)",
        flush=True,
    )
    _reset_to_pinned_prompt()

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
        "encode_pieces": lambda text: [(int(t), str(sp.id_to_piece(int(t)))) for t in sp.encode(text)],
        "on_reset": _reset_to_pinned_prompt,
        "on_session_close": _reset_to_pinned_prompt,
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
    executor: ThreadPoolExecutor | None = None,
    owns_executor: bool | None = None,
) -> None:
    """Serve /health and /v1/duplex with an optional loaded PersonaPlex runtime."""
    if runtime is None:
        bridge = PersonaPlexBridge(
            silence_step,
            host=host,
            port=port,
            ready=False,
            executor=executor,
            owns_executor=owns_executor,
        )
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
            encode_pieces=runtime.get("encode_pieces"),
            on_reset=runtime.get("on_reset"),
            on_session_close=runtime["on_session_close"],
            executor=executor,
            owns_executor=owns_executor,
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
    # Create the single GPU worker before loading weights so HIP graph capture
    # and all later replays share the exact same OS thread and ROCm TLS stream.
    gpu_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="personaplex-gpu")
    try:
        runtime = None
        if not args.no_model:
            runtime = gpu_executor.submit(
                load_personaplex_runtime,
                args.personaplex_dir,
                voice_prompt=args.voice_prompt,
                persona_prompt=args.persona_prompt,
            ).result()
        asyncio.run(
            serve_bridge(
                args.host,
                args.port,
                runtime=runtime,
                executor=gpu_executor,
                owns_executor=True,
            )
        )
    finally:
        gpu_executor.shutdown(wait=True, cancel_futures=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
