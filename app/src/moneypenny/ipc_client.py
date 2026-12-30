"""Async Unix Domain Socket IPC client talking to `moneypenny-media` (Rust).

Exact wire protocol match with `media/src/ipc.rs`:
  [u32 BE length][u8 kind][payload]
  - 0x01: Control JSON (UTF-8)
  - 0x02: RX Voice PCM (Rust -> Python): [i32 BE speaker_clid][u8 flags][s16le mono]
    flags bit0=DTX, bit1=24 kHz (else 16 kHz), bit2=whisper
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


def strip_lone_surrogates(value: Any) -> Any:
    """Drop lone UTF-16 surrogates so sqlite and UTF-8 logs can hold the value.

    TeamSpeak and model JSON can carry ``\\uD800``-``\\uDFFF`` escapes. Python
    keeps those as surrogate code points, then sqlite3 and ``str.encode('utf-8')``
    raise and the chat command never replies.
    """
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            return value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, list):
        return [strip_lone_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {str(key): strip_lone_surrogates(item) for key, item in value.items()}
    return value


FRAME_CONTROL_JSON = 0x01
FRAME_RX_VOICE_PCM = 0x02
FRAME_TX_VOICE_PCM = 0x03
FRAME_TX_VOICE_END = 0x04
FRAME_MIX_PCM = 0x05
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
        self._voice_task: asyncio.Task[None] | None = None
        self._rx_voice_queue: asyncio.Queue[tuple[int, bool, bytes, int, bool]] = asyncio.Queue(maxsize=512)
        self._bg_event_tasks: set[asyncio.Task[None]] = set()
        self._mix_subscribers: set[asyncio.Queue[bytes]] = set()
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
        if self._voice_task is None or self._voice_task.done():
            self._voice_task = asyncio.create_task(self._voice_worker(), name="media-ipc-voice")

    async def stop(self) -> None:
        self._stop.set()
        await self._close_transport()
        for t in (self._task, self._voice_task):
            if t:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        self._task = None
        self._voice_task = None
        for bt in list(self._bg_event_tasks):
            bt.cancel()
        self._bg_event_tasks.clear()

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
                if self._mix_subscribers:
                    await self.set_audio_tee(True)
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

    async def _voice_worker(self) -> None:
        while not self._stop.is_set():
            speaker_id, dtx_flag, pcm_16k, sample_rate, is_whisper = await self._rx_voice_queue.get()
            if self._on_rx_voice is not None:
                try:
                    await self._on_rx_voice(
                        speaker_id,
                        dtx_flag,
                        pcm_16k,
                        sample_rate=sample_rate,
                        is_whisper=is_whisper,
                    )
                except Exception as exc:
                    log.warning("RX voice handler error: %s", exc)

    def _spawn_event_task(self, ev: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        cb = self._on_event

        async def _runner() -> None:
            try:
                await cb(ev)
            except Exception as exc:
                safe = str(exc).encode("utf-8", "backslashreplace").decode("ascii")
                log.warning("IPC event handler failed (%s): %s", ev.get("event"), safe, exc_info=True)

        task = asyncio.create_task(_runner())
        self._bg_event_tasks.add(task)
        task.add_done_callback(self._bg_event_tasks.discard)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        """Pure socket reader: NEVER awaits downstream handlers that could issue re-entrant IPC requests."""
        while not self._stop.is_set():
            frame = await read_frame(reader)
            if frame is None:
                return
            kind, payload = frame
            if kind == FRAME_CONTROL_JSON:
                ev = strip_lone_surrogates(json.loads(payload.decode("utf-8")))
                self._handle_control_event(ev)
            elif kind == FRAME_RX_VOICE_PCM and len(payload) >= 5:
                speaker_id, flags = struct.unpack(">iB", payload[:5])
                dtx_flag = bool(flags & 0x01)
                sample_rate = 24000 if (flags & 0x02) else 16000
                is_whisper = bool(flags & 0x04)
                if self._rx_voice_queue.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        self._rx_voice_queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    self._rx_voice_queue.put_nowait((speaker_id, dtx_flag, payload[5:], sample_rate, is_whisper))
            elif kind == FRAME_MIX_PCM and payload:
                for sub_q in list(self._mix_subscribers):
                    if sub_q.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            sub_q.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        sub_q.put_nowait(payload)

    def _handle_control_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("event")
        if etype == "hello":
            self.hello_info = ev
            self.ts_connected = bool(ev.get("ts_connected"))
            self.ts_client_id = int(ev.get("ts_client_id", 0))
            self.ts_channel_id = int(ev.get("ts_channel_id", 0))
            self.native_opus = bool(ev.get("native_opus"))
        elif etype == "ts_connected":
            self.ts_connected = True
            if int(ev.get("ts_client_id") or 0) > 0:
                self.ts_client_id = int(ev["ts_client_id"])
            if int(ev.get("ts_channel_id") or 0) > 0:
                self.ts_channel_id = int(ev["ts_channel_id"])
        elif etype == "ts_disconnected":
            self.ts_connected = False
            self.ts_client_id = 0
            self.ts_channel_id = 0
        elif etype == "ts_client_moved" and int(ev.get("client_id", -1)) == self.ts_client_id > 0:
            self.ts_channel_id = int(ev.get("target_channel_id", self.ts_channel_id))

        req_id = ev.get("id")
        if isinstance(req_id, str) and req_id in self._pending:
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(ev)
            return

        self._spawn_event_task(ev)

    async def subscribe_mix_pcm(self) -> asyncio.Queue[bytes]:
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        was_empty = len(self._mix_subscribers) == 0
        self._mix_subscribers.add(q)
        if was_empty and self.connected:
            await self.set_audio_tee(True)
        return q

    async def unsubscribe_mix_pcm(self, q: asyncio.Queue[bytes]) -> None:
        self._mix_subscribers.discard(q)
        if not self._mix_subscribers and self.connected:
            await self.set_audio_tee(False)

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
        res = await self.request({"cmd": "status"}, timeout=3.0)
        if res is not None:
            if "ts_connected" in res:
                self.ts_connected = bool(res.get("ts_connected"))
            if "ts_client_id" in res and int(res.get("ts_client_id") or 0) > 0:
                self.ts_client_id = int(res["ts_client_id"])
            if "ts_channel_id" in res and int(res.get("ts_channel_id") or 0) > 0:
                self.ts_channel_id = int(res["ts_channel_id"])
        return res

    async def list_clients(self) -> list[dict[str, Any]]:
        res = await self.request({"cmd": "list_clients"}, timeout=3.0)
        return list(res.get("clients", [])) if res else []

    async def list_channels(self) -> list[dict[str, Any]]:
        res = await self.request({"cmd": "list_channels"}, timeout=3.0)
        return list(res.get("channels", [])) if res else []

    async def list_server_groups(self) -> list[dict[str, Any]]:
        res = await self.request({"cmd": "list_server_groups"}, timeout=3.0)
        return list(res.get("groups", [])) if res else []

    async def send_chat(self, body: str, *, target: str = "channel", target_id: int | None = None) -> bool:
        return await self.send_cmd({"cmd": "send_chat", "target": target, "target_id": target_id, "body": body})

    async def set_hud(
        self,
        *,
        client_description: str | None = None,
        channel_id: int | None = None,
        channel_topic: str | None = None,
        channel_description: str | None = None,
    ) -> bool:
        return await self.send_cmd(
            {
                "cmd": "set_hud",
                "client_description": client_description,
                "channel_id": channel_id,
                "channel_topic": channel_topic,
                "channel_description": channel_description,
            }
        )

    async def play(
        self,
        track_id: str,
        source: str,
        *,
        seek_seconds: float = 0.0,
        audio_filter: str | None = None,
        max_seconds: float | None = None,
        crossfade_ms: int = 0,
    ) -> bool:
        return await self.send_cmd(
            {
                "cmd": "play",
                "track_id": track_id,
                "source": source,
                "seek_seconds": seek_seconds,
                "audio_filter": audio_filter,
                "max_seconds": max_seconds,
                "crossfade_ms": max(0, int(crossfade_ms)),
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

    async def set_rx_voice_config(self, sample_rate: int) -> bool:
        if sample_rate not in (16000, 24000):
            return False
        return await self.send_cmd({"cmd": "set_rx_voice_config", "sample_rate": int(sample_rate)})

    async def flush_voice(self) -> bool:
        return await self.send_cmd({"cmd": "flush_voice"})

    async def set_icecast(self, url: str | None) -> bool:
        return await self.send_cmd({"cmd": "set_icecast", "url": url or None})

    async def set_audio_tee(self, enabled: bool) -> bool:
        return await self.send_cmd({"cmd": "set_audio_tee", "enabled": bool(enabled)})

    async def join_channel(self, *, channel_id: int | None = None, channel_name: str | None = None) -> bool:
        return await self.send_cmd({"cmd": "join_channel", "channel_id": channel_id, "channel_name": channel_name})

    async def move_client(self, client_id: int, channel_id: int) -> bool:
        return await self.send_cmd({"cmd": "move_client", "client_id": int(client_id), "channel_id": int(channel_id)})

    async def kick_client(self, client_id: int, message: str = "Kicked by Moneypenny") -> bool:
        return await self.send_cmd({"cmd": "kick_client", "client_id": int(client_id), "message": message})

    async def _admin_rpc(self, cmd: dict[str, Any], *, timeout: float = 5.0) -> tuple[bool, str, dict[str, Any]]:
        if not self.connected:
            return False, "Media appliance IPC is offline.", {}
        res = await self.request(cmd, timeout=timeout)
        if res is None:
            return False, "Timed out waiting for media appliance response.", {}
        return bool(res.get("ok")), str(res.get("message") or ""), res

    async def send_chat_rpc(
        self, body: str, *, target: str = "channel", target_id: int | None = None
    ) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc(
            {"cmd": "send_chat", "target": target, "target_id": target_id, "body": body}
        )
        return ok, msg

    async def join_channel_rpc(
        self, *, channel_id: int | None = None, channel_name: str | None = None
    ) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc(
            {"cmd": "join_channel", "channel_id": channel_id, "channel_name": channel_name}
        )
        if ok and channel_id is not None and int(channel_id) > 0:
            self.ts_channel_id = int(channel_id)
        return ok, msg

    async def move_client_rpc(self, client_id: int, channel_id: int) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc(
            {"cmd": "move_client", "client_id": int(client_id), "channel_id": int(channel_id)}
        )
        return ok, msg

    async def kick_client_rpc(
        self,
        client_id: int,
        message: str = "Kicked by Colonel Moneypenny",
        *,
        from_server: bool = True,
    ) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc(
            {
                "cmd": "kick_client",
                "client_id": int(client_id),
                "from_server": bool(from_server),
                "message": message,
            }
        )
        return ok, msg

    async def ban_client_rpc(
        self,
        *,
        client_id: int | None = None,
        uid: str | None = None,
        duration_seconds: int = 0,
        reason: str = "Banned by Colonel Moneypenny",
    ) -> tuple[bool, str, int | None]:
        ok, msg, res = await self._admin_rpc(
            {
                "cmd": "ban_client",
                "client_id": int(client_id) if client_id is not None else None,
                "uid": uid or None,
                "duration_seconds": max(0, int(duration_seconds)),
                "reason": reason,
            }
        )
        raw_ban_id = res.get("ban_id")
        ban_id = int(raw_ban_id) if isinstance(raw_ban_id, (int, str)) and str(raw_ban_id).isdigit() else None
        return ok, msg, ban_id

    async def unban_client_rpc(self, ban_id: int) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc({"cmd": "unban_client", "ban_id": int(ban_id)})
        return ok, msg

    async def list_bans(self) -> tuple[bool, list[dict[str, Any]], str]:
        if not self.connected:
            return False, [], "Media appliance IPC is offline."
        res = await self.request({"cmd": "list_bans"}, timeout=5.0)
        if res is None:
            return False, [], "Timed out waiting for media appliance response."
        ok = bool(res.get("ok"))
        bans = list(res.get("bans") or [])
        err = str(res.get("error") or "")
        return ok, bans, err

    async def modify_server_group_rpc(
        self,
        sgid: int,
        *,
        client_db_id: int = 0,
        client_id: int | None = None,
        add: bool = True,
    ) -> tuple[bool, str]:
        ok, msg, _ = await self._admin_rpc(
            {
                "cmd": "modify_server_group",
                "sgid": int(sgid),
                "client_db_id": max(0, int(client_db_id)),
                "client_id": int(client_id) if client_id is not None else None,
                "add": bool(add),
            }
        )
        return ok, msg

    async def set_nickname(self, nickname: str) -> bool:
        clean = nickname.strip()[:30]
        if not clean:
            return False
        return await self.send_cmd({"cmd": "set_nickname", "nickname": clean})

    async def set_whisper_target(
        self,
        *,
        channels: list[int] | None = None,
        clients: list[int] | None = None,
        server_group_id: int | None = None,
        all_clients: bool = False,
    ) -> bool:
        return await self.send_cmd(
            {
                "cmd": "set_whisper_target",
                "channels": [int(c) for c in (channels or []) if int(c) > 0],
                "clients": [int(c) for c in (clients or []) if int(c) > 0],
                "server_group_id": int(server_group_id) if server_group_id else None,
                "all_clients": bool(all_clients),
            }
        )

    async def clear_whisper_target(self) -> bool:
        return await self.set_whisper_target()
