"""Live cross-language integration test: real Rust `moneypenny-media` <-> Python `MediaIpcClient`."""

from __future__ import annotations

import asyncio
import os
import stat
import struct
from pathlib import Path

import pytest

from moneypenny.ipc_client import MediaIpcClient


@pytest.mark.asyncio
async def test_live_rust_media_and_python_ipc_roundtrip(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    media_bin = repo_root / "media" / "target" / "debug" / "moneypenny-media"
    if not media_bin.is_file():
        pytest.skip(f"Rust media binary not built yet at {media_bin}")

    sock_path = tmp_path / "media.sock"
    data_dir = tmp_path / "data"
    music_dir = tmp_path / "music"
    data_dir.mkdir()
    music_dir.mkdir()

    proc = await asyncio.create_subprocess_exec(
        str(media_bin),
        "--socket",
        str(sock_path),
        "--data-dir",
        str(data_dir),
        "--music-dir",
        str(music_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    client = MediaIpcClient(sock_path)
    try:
        # Wait for Rust appliance to bind the UDS socket
        for _ in range(40):
            if sock_path.exists():
                break
            await asyncio.sleep(0.05)
        assert sock_path.exists(), "moneypenny-media failed to bind UDS socket"
        if os.name == "posix":
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

        client.start()
        for _ in range(40):
            if client.connected and client.hello_info:
                break
            await asyncio.sleep(0.05)

        assert client.connected is True
        assert client.native_opus is True
        assert await client.ping() is True

        # Exercise volume, ducking, and Bus B Piper-format 22050 Hz mono PCM streaming!
        await client.set_volume(37.0)
        await client.set_duck(True, 12.0)

        utterance_id = client.next_utterance_id()
        # 200 ms of 22050 Hz mono s16le PCM (4410 samples)
        pcm_22k = struct.pack("<4410h", *([4000] * 4410))
        assert await client.push_voice_pcm(utterance_id, pcm_22k, sample_rate=22050, channels=1)
        assert await client.end_voice_utterance(utterance_id)

        st = await client.get_status()
        assert st is not None
        assert st["event"] == "status"
        assert st["native_opus"] is True
        assert abs(st["playback"]["volume"] - 37.0) < 0.1

        # Instant barge-in flush
        assert await client.flush_voice()
        await client.set_duck(False)
    finally:
        await client.stop()
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            proc.kill()
