"""Async Unix Domain Socket IPC client talking to `moneypenny-media` (Rust).

Exact wire protocol match with `media/src/ipc.rs`:
  [u32 BE length][u8 kind][payload]
  - 0x01: Control JSON (UTF-8)
  - 0x02: RX Voice PCM (Rust -> Python): [i32 BE speaker_clid][u8 dtx][16 kHz mono s16le]
  - 0x03: TX Voice PCM (Python -> Rust): [u32 BE utterance_id][u8 channels][u32 BE sample_rate][s16le]
  - 0x04: TX Voice End (Python -> Rust): [u32 BE utterance_id]
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FRAME_CONTROL_JSON = 0x01
FRAME_RX_VOICE_PCM = 0x02
FRAME_TX_VOICE_PCM = 0x03
FRAME_TX_VOICE_END = 0x04
MAX_FRAME_BYTES = 1024 * 1024

ControlCallback = Callable[[dict[str, Any]], Awaitable[None]]
RxVoiceCallback = Callable[[int, bool, bytes], Awaitable[None]]


async def write_frame(writer: asyncio.StreamWriter, kind: int, payload: bytes) -> None:
    if len(payload) + 1 > MAX_FRAME_BYTES:
        raise ValueError("IPC frame exceeds MAX_FRAME_BYTES")
    header = struct.pack(">IB", len(payload) + 1, kind)
    writer.write(header + payload)
    await writer.drain()


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    try:
        hdr = await reader.readexactly(4)
    except asyncio.IncompleteReadError:
        return None
    (length,) = struct.unpack(">I", hdr)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid IPC frame length: {length}")
    body = await reader.readexactly(length)
    return body[0], body[1:]


class MediaIpcClient:
    """Resilient async client connecting `moneypenny-app` to `moneypenny-media`."""

    def __init__(
        self,
        socket_path: Path,
        *,
        on_event: ControlCallback | None = None,
        on_rx_voice: RxVoiceCallback | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._on_event = on_event
        self._on_rx_voice = on_rx_voice
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.connected: bool = False
        self.hello_info: dict[str, Any] = {}
        self.ts_connected: bool = False
        self.ts_client_id: int = 0
        self.ts_channel_id: int = 0
        self.native_opus: bool = False
        self._utterance_seq: int = 0

    def set_handlers(
        self,
        *,
        on_event: ControlCallback | None = None,
        on_rx_voice: RxVoiceCallback | None = None,
    ) -> None:
        if on_event is not None:
            self._on_event = on_event
        if on_rx_voice is not None:
            self._on_rx_voice = on_rx_voice

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._supervisor(), name="media-ipc")

    async def stop(self) -> None:
        self._stop.set()
        await self._close_transport()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _close_transport(self) -> None:
        self.connected = False
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError as exc:
                log.debug("IPC writer close error: %s", exc)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("IPC disconnected"))
        self._pending.clear()

    async def _supervisor(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
                self._reader = reader
                self._writer = writer
                self.connected = True
                backoff = 0.5
                log.info("Connected to moneypenny-media at %s", self.socket_path)
                await self._read_loop(reader)
            except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
                log.debug("Media IPC connect pending (%s): %s", self.socket_path, exc)
            except Exception as exc:
                log.warning("Media IPC loop error: %s", exc)
            finally:
                await self._close_transport()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except TimeoutError:
                backoff = min(backoff * 2.0, 5.0)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while not self._stop.is_set():
            frame = await read_frame(reader)
            if frame is None:
                return
            kind, payload = frame
            if kind == FRAME_CONTROL_JSON:
                ev = json.loads(payload.decode("utf-8"))
                await self._handle_control_event(ev)
            elif kind == FRAME_RX_VOICE_PCM and len(payload) >= 5:
                speaker_id, dtx_flag = struct.unpack(">iB", payload[:5])
                if self._on_rx_voice is not None:
                    await self._on_rx_voice(speaker_id, bool(dtx_flag), payload[5:])

    async def _handle_control_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("event")
        if etype == "hello":
            self.hello_info = ev
            self.ts_connected = bool(ev.get("ts_connected"))
            self.ts_client_id = int(ev.get("ts_client_id", 0))
            self.ts_channel_id = int(ev.get("ts_channel_id", 0))
            self.native_opus = bool(ev.get("native_opus"))
        elif etype == "ts_connected":
            self.ts_connected = True
        elif etype == "ts_disconnected":
            self.ts_connected = False

        req_id = ev.get("id")
        if isinstance(req_id, str) and req_id in self._pending:
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(ev)
            return

        if self._on_event is not None:
            await self._on_event(ev)

    async def send_cmd(self, cmd: dict[str, Any]) -> bool:
        writer = self._writer
        if writer is None or not self.connected:
            return False
        raw = json.dumps(cmd).encode("utf-8")
        async with self._write_lock:
            try:
                await write_frame(writer, FRAME_CONTROL_JSON, raw)
                return True
            except OSError:
                return False

    async def request(self, cmd: dict[str, Any], *, timeout: float = 4.0) -> dict[str, Any] | None:
        req_id = uuid.uuid4().hex[:12]
        cmd_with_id = {**cmd, "id": req_id}
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        ok = await self.send_cmd(cmd_with_id)
        if not ok:
            self._pending.pop(req_id, None)
            return None
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending.pop(req_id, None)
            return None

    def next_utterance_id(self) -> int:
        self._utterance_seq = (self._utterance_seq + 1) & 0xFFFFFFFF
        return self._utterance_seq or 1

    async def push_voice_pcm(
        self, utterance_id: int, pcm: bytes, *, sample_rate: int = 22050, channels: int = 1
    ) -> bool:
        writer = self._writer
        if writer is None or not self.connected or not pcm:
            return False
        # Chunk large buffers cleanly under MAX_FRAME_BYTES
        chunk_size = 64 * 1024
        async with self._write_lock:
            try:
                for off in range(0, len(pcm), chunk_size):
                    part = pcm[off : off + chunk_size]
                    header = struct.pack(">IBI", utterance_id, channels, sample_rate)
                    await write_frame(writer, FRAME_TX_VOICE_PCM, header + part)
                return True
            except OSError:
                return False

    async def end_voice_utterance(self, utterance_id: int) -> bool:
        writer = self._writer
        if writer is None or not self.connected:
            return False
        async with self._write_lock:
            try:
                await write_frame(writer, FRAME_TX_VOICE_END, struct.pack(">I", utterance_id))
                return True
            except OSError:
                return False

    # ── High-Level Typed Media & TS Helpers ──────────────────────────────────

    async def ping(self) -> bool:
        res = await self.request({"cmd": "ping"}, timeout=2.0)
        return res is not None and res.get("event") == "pong"

    async def get_status(self) -> dict[str, Any] | None:
        return await self.request({"cmd": "status"}, timeout=3.0)

    async def list_clients(self) -> list[dict[str, Any]]:
        res = await self.request({"cmd": "list_clients"}, timeout=3.0)
        return list(res.get("clients", [])) if res else []

    async def list_channels(self) -> list[dict[str, Any]]:
        res = await self.request({"cmd": "list_channels"}, timeout=3.0)
        return list(res.get("channels", [])) if res else []

    async def send_chat(self, body: str, *, target: str = "channel", target_id: int | None = None) -> bool:
        return await self.send_cmd({"cmd": "send_chat", "target": target, "target_id": target_id, "body": body})

    async def play(
        self,
        track_id: str,
        source: str,
        *,
        seek_seconds: float = 0.0,
        audio_filter: str | None = None,
        max_seconds: float | None = None,
    ) -> bool:
        return await self.send_cmd(
            {
                "cmd": "play",
                "track_id": track_id,
                "source": source,
                "seek_seconds": seek_seconds,
                "audio_filter": audio_filter,
                "max_seconds": max_seconds,
            }
        )

    async def stop_playback(self) -> bool:
        return await self.send_cmd({"cmd": "stop"})

    async def pause(self) -> bool:
        return await self.send_cmd({"cmd": "pause"})

    async def resume(self) -> bool:
        return await self.send_cmd({"cmd": "resume"})

    async def seek(self, seconds: float) -> bool:
        return await self.send_cmd({"cmd": "seek", "seconds": float(seconds)})

    async def set_volume(self, volume: float) -> bool:
        return await self.send_cmd({"cmd": "set_volume", "volume": float(volume)})

    async def set_duck(self, active: bool, duck_volume: float | None = None) -> bool:
        return await self.send_cmd({"cmd": "set_duck", "active": active, "duck_volume": duck_volume})

    async def flush_voice(self) -> bool:
        return await self.send_cmd({"cmd": "flush_voice"})

    async def join_channel(self, *, channel_id: int | None = None, channel_name: str | None = None) -> bool:
        return await self.send_cmd({"cmd": "join_channel", "channel_id": channel_id, "channel_name": channel_name})

    async def move_client(self, client_id: int, channel_id: int) -> bool:
        return await self.send_cmd({"cmd": "move_client", "client_id": int(client_id), "channel_id": int(channel_id)})

    async def kick_client(self, client_id: int, message: str = "Kicked by Moneypenny") -> bool:
        return await self.send_cmd({"cmd": "kick_client", "client_id": int(client_id), "message": message})
