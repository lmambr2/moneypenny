"""Live cross-language integration test: real Rust `moneypenny-media` <-> Python `MediaIpcClient`."""

from __future__ import annotations

import asyncio
import os
import stat
import struct
from pathlib import Path
from typing import Any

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
    reentrant_status: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()

    async def on_event(ev: dict[str, Any]) -> None:
        # B1 regression guard: calling `get_status()` inside `on_event` MUST NOT self-deadlock!
        if ev.get("event") == "hello" and not reentrant_status.done():
            st_inner = await client.get_status()
            reentrant_status.set_result(st_inner)

    client.set_handlers(on_event=on_event)
    try:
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

        # Verify B1 re-entrant RPC inside `hello` event handler completed cleanly
        inner_res = await asyncio.wait_for(reentrant_status, timeout=2.0)
        assert inner_res is not None and inner_res["event"] == "status"

        # Exercise volume, ducking (`B8`), and live `FRAME_MIX_PCM` (`0x05`) audio tee (`E5`)!
        await client.set_volume(37.0)
        await client.set_duck(True, 12.0)

        mix_q = await client.subscribe_mix_pcm()
        try:
            utterance_id = client.next_utterance_id()
            # 200 ms of 22050 Hz mono s16le PCM (4410 samples)
            pcm_22k = struct.pack("<4410h", *([6000] * 4410))
            assert await client.push_voice_pcm(utterance_id, pcm_22k, sample_rate=22050, channels=1)
            assert await client.end_voice_utterance(utterance_id)

            # Collect frames from `0x05` MixPcm tee and verify non-silent Bus B audio arrived
            got_non_silent = False
            for _ in range(15):
                frame = await asyncio.wait_for(mix_q.get(), timeout=1.0)
                assert len(frame) == 3840
                if any(b != 0 for b in frame):
                    got_non_silent = True
                    break
            assert got_non_silent, "Expected non-silent 48 kHz stereo PCM on FRAME_MIX_PCM tee"
        finally:
            await client.unsubscribe_mix_pcm(mix_q)

        st = await client.get_status()
        assert st is not None
        assert st["event"] == "status"
        assert st["native_opus"] is True
        assert abs(st["playback"]["volume"] - 37.0) < 0.1
        assert abs(st["playback"]["duck_volume"] - 12.0) < 0.1

        # Instant barge-in flush
        assert await client.flush_voice()
        await client.set_duck(False)

        # TS admin RPCs return structured ok=False errors cleanly when TS6_HOST is unset
        ok_kick, msg_kick = await client.kick_client_rpc(42, "test", from_server=True)
        assert ok_kick is False and "not connected" in msg_kick.lower()
        ok_ban, msg_ban, ban_id = await client.ban_client_rpc(client_id=42, duration_seconds=60, reason="test")
        assert ok_ban is False and ban_id is None and "not connected" in msg_ban.lower()
        ok_unban, msg_unban = await client.unban_client_rpc(1)
        assert ok_unban is False and "not connected" in msg_unban.lower()
        ok_bans, bans, err_bans = await client.list_bans()
        assert ok_bans is False and bans == [] and "not connected" in err_bans.lower()
        ok_sg, msg_sg = await client.modify_server_group_rpc(6, client_db_id=5, add=True)
        assert ok_sg is False and "not connected" in msg_sg.lower()
    finally:
        await client.stop()
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            proc.kill()
