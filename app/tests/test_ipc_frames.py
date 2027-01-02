"""IPC frame bounds and lone-surrogate stripping tests."""

from __future__ import annotations

import asyncio
import json
import struct
from pathlib import Path
from typing import Any

import pytest

from moneypenny.ipc_client import (
    FRAME_CONTROL_JSON,
    MAX_FRAME_BYTES,
    MediaIpcClient,
    read_frame,
    write_frame,
)


class MockWriter:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return


async def _server_with_bytes(data: bytes) -> tuple[asyncio.Server, int]:
    async def feed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(feed, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.asyncio
async def test_write_read_frame_roundtrip() -> None:
    payload = b'{"event":"ping"}'
    captured: list[tuple[int, bytes]] = []

    async def feed_collector(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            res = await read_frame(reader)
            captured.append(res)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(feed_collector, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await write_frame(writer, FRAME_CONTROL_JSON, payload)
    writer.close()
    await writer.wait_closed()
    await asyncio.sleep(0.1)
    server.close()
    await server.wait_closed()

    assert captured and captured[0][0] == FRAME_CONTROL_JSON
    assert captured[0][1] == payload


@pytest.mark.asyncio
async def test_write_frame_exceeds_max_raises_and_writes_nothing() -> None:
    writer = MockWriter()
    payload = b"x" * MAX_FRAME_BYTES
    with pytest.raises(ValueError, match="IPC frame exceeds MAX_FRAME_BYTES"):
        await write_frame(writer, FRAME_CONTROL_JSON, payload)  # type: ignore[arg-type]
    assert writer.data == b""


@pytest.mark.asyncio
async def test_read_frame_rejects_zero_and_oversized_length() -> None:
    for bad_len in (0, MAX_FRAME_BYTES + 1):
        server, port = await _server_with_bytes(struct.pack(">I", bad_len))
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        with pytest.raises(ValueError):
            await read_frame(reader)
        writer.close()
        await writer.wait_closed()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_read_frame_returns_none_on_empty_eof() -> None:
    server, port = await _server_with_bytes(b"")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    assert await read_frame(reader) is None
    writer.close()
    await writer.wait_closed()
    server.close()
    await server.wait_closed()


@pytest.mark.asyncio
async def test_lone_surrogate_stripped_before_event_handler() -> None:
    client = MediaIpcClient(Path("/tmp/nonexistent-ipc.sock"))
    received: list[dict[str, Any]] = []

    async def on_event(ev: dict[str, Any]) -> None:
        received.append(ev)
        client._stop.set()

    client.set_handlers(on_event=on_event)
    payload = json.dumps({"event": "hello", "msg": "a\ud800b"}).encode("utf-8")
    frame = struct.pack(">IB", len(payload) + 1, FRAME_CONTROL_JSON) + payload
    server, port = await _server_with_bytes(frame)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        await client._read_loop(reader)
        await asyncio.gather(*list(client._bg_event_tasks), return_exceptions=True)
    finally:
        writer.close()
        await writer.wait_closed()
        server.close()
        await server.wait_closed()

    assert received
    ev = received[-1]
    assert ev["event"] == "hello"
    msg = ev["msg"]
    assert all(not (0xD800 <= ord(ch) <= 0xDFFF) for ch in msg)
    msg.encode("utf-8")
