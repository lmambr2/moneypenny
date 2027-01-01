"""Focused tests for the saved-queue resume ordering in AppRuntime."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from moneypenny.config import RuntimePaths, Secrets
from moneypenny.music import Track
from moneypenny.runtime import AppRuntime


def _make_runtime(tmp_path: Path) -> AppRuntime:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    paths.doctrine_dir.mkdir(parents=True, exist_ok=True)
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="cid",
        spotify_client_secret="csec",
        mcp_token="tok",
        session_secret="sec",
    )
    return AppRuntime(paths, secrets)


class _FakeHud:
    def __init__(self) -> None:
        self.syncs = 0

    async def sync_now(self, **_kw: Any) -> bool:
        self.syncs += 1
        return True


class _FakeIpc:
    def __init__(self) -> None:
        self.connected = True
        self.ts_connected = True
        self.ts_client_id = 1
        self.ts_channel_id = 5
        self.native_opus = True
        self.chats: list[tuple[str, str, int | None]] = []
        self.nicknames: list[str] = []
        self.clients: list[dict[str, Any]] = [
            {"id": 1, "nickname": "Moneypenny", "channel_id": 5, "client_type": 0, "server_groups": []},
            {"id": 10, "nickname": "Commander", "channel_id": 5, "client_type": 0, "server_groups": ["6"]},
        ]
        self.listed = False
        self.joined: list[Any] = []

    async def send_chat(self, body: str, *, target: str = "channel", target_id: int | None = None) -> bool:
        self.chats.append((target, body, target_id))
        return True

    async def send_cmd(self, _cmd: dict[str, Any]) -> bool:
        return True

    async def set_hud(self, **_kw: Any) -> bool:
        return True

    async def set_rx_voice_config(self, _sample_rate: int) -> bool:
        return True

    async def set_icecast(self, _url: str | None) -> bool:
        return True

    async def set_nickname(self, nickname: str) -> bool:
        self.nicknames.append(nickname)
        return True

    async def list_clients(self) -> list[dict[str, Any]]:
        self.listed = True
        return list(self.clients)

    async def list_channels(self) -> list[dict[str, Any]]:
        return [{"id": 5, "name": "Ops"}]

    async def join_channel_rpc(
        self, *, channel_id: int | None = None, channel_name: str | None = None
    ) -> tuple[bool, Any]:
        self.joined.append(channel_id if channel_id is not None else channel_name)
        return True, None

    async def get_status(self) -> dict[str, Any]:
        return {"playback": {"playing": False}}

    async def play(self, track_id: str, source: str, **_kw: Any) -> bool:
        return True

    async def stop_playback(self) -> bool:
        return True

    async def pause(self) -> bool:
        return True

    async def resume(self) -> bool:
        return True

    def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


@pytest.fixture
def runtime(tmp_path: Path):
    r = _make_runtime(tmp_path)
    r.ipc = _FakeIpc()
    r.hud = _FakeHud()
    r._library_ready = True
    r.settings.radio.enabled = True
    r.radio.enabled = True
    return r


def test_radio_should_fill_waits_for_saved_queue(runtime: AppRuntime) -> None:
    music = runtime.music

    # _resumed_saved_queue missing/False -> False
    music.current = None
    music.paused = False
    music.queue.clear()
    music._resumed_saved_queue = False
    assert runtime._radio_should_fill() is False
    assert runtime._radio_should_fill() is False

    # paused -> False
    music._resumed_saved_queue = True
    music.paused = True
    assert runtime._radio_should_fill() is False

    # queue non-empty -> False
    music.paused = False
    music.queue.append(Track(track_key="q-1", platform="local", source="local", title="Q", artist=""))
    assert runtime._radio_should_fill() is False
    music.queue.clear()

    # all conditions met -> True
    assert runtime._radio_should_fill() is True


@pytest.mark.asyncio
async def test_hello_does_not_play_before_reconcile(runtime: AppRuntime) -> None:
    ipc = runtime.ipc
    assert isinstance(ipc, _FakeIpc)

    def _arm() -> None:
        # Simulate restore of the saved queue (this task stubs rather than really
        # loading/decoding the file).
        runtime.music._resumed_saved_queue = True

    async def _play_armed() -> Any:
        # Stub: must run only after reconcile side effects have happened.
        assert ipc.listed is True, "play must not start before reconcile"
        return None

    runtime.music.arm_saved_queue = _arm  # type: ignore[method-assign]
    runtime.music.play_armed_queue = _play_armed  # type: ignore[method-assign]

    # Track whether Now Playing announce happened before reconcile started.
    announce_calls_before_reconcile = False
    original_send_chat = ipc.send_chat

    async def _recording_send_chat(body: str, **_kw: Any) -> bool:
        nonlocal announce_calls_before_reconcile
        if not ipc.listed:
            announce_calls_before_reconcile = True
        return await original_send_chat(body, **_kw)

    ipc.send_chat = _recording_send_chat  # type: ignore[method-assign]

    await runtime._on_ipc_event({"event": "hello"})

    assert ipc.listed is True, "reconcile (list_clients) must run"
    assert announce_calls_before_reconcile is False, "Now Playing announce must not run before reconcile"


def _only_the_bot(runtime: AppRuntime) -> None:
    ipc = runtime.ipc
    assert isinstance(ipc, _FakeIpc)
    ipc.clients = [
        {"id": 1, "nickname": "Moneypenny", "channel_id": 5, "client_type": 0, "server_groups": []},
    ]


@pytest.mark.asyncio
async def test_hello_leaves_saved_queue_paused_in_an_empty_channel(runtime: AppRuntime) -> None:
    _only_the_bot(runtime)
    runtime.music.queue.append(Track(track_key="now", platform="local", source="local", title="Now", artist=""))
    started: list[str] = []

    async def _start(*_a: Any, **_k: Any) -> None:
        started.append("played")

    runtime.music._start_track = _start  # type: ignore[method-assign]
    await runtime._on_ipc_event({"event": "hello"})
    assert started == []
    assert runtime._radio_paused_alone is True
    assert [track.track_key for track in runtime.music.queue] == ["now"]


@pytest.mark.asyncio
async def test_hello_does_not_mark_a_user_pause_as_alone(runtime: AppRuntime) -> None:
    _only_the_bot(runtime)
    runtime.music.queue.append(Track(track_key="now", platform="local", source="local", title="Now", artist=""))
    runtime.music.paused = True
    runtime.music.paused_reason = "user"
    await runtime._on_ipc_event({"event": "hello"})
    assert runtime.music.paused is True
    assert runtime.music.paused_reason == "user"
    assert runtime._radio_paused_alone is False


@pytest.mark.asyncio
async def test_hello_holds_queue_when_radio_is_off(runtime: AppRuntime) -> None:
    _only_the_bot(runtime)
    runtime.radio.enabled = False
    runtime.settings.radio.enabled = False
    runtime.music.queue.append(Track(track_key="now", platform="local", source="local", title="Now", artist=""))
    started: list[str] = []

    async def _start(*_a: Any, **_k: Any) -> None:
        started.append("played")

    runtime.music._start_track = _start  # type: ignore[method-assign]
    await runtime._on_ipc_event({"event": "hello"})
    assert started == []
    assert runtime._radio_paused_alone is True
    assert [track.track_key for track in runtime.music.queue] == ["now"]


@pytest.mark.asyncio
async def test_live_playback_is_not_treated_as_an_alone_pause(runtime: AppRuntime) -> None:
    runtime.music.current = Track(track_key="live", platform="local", source="local", title="Live", artist="")
    runtime.music.paused = False
    runtime.music.paused_reason = "alone"
    await runtime._on_ipc_event({"event": "hello"})
    assert runtime._radio_paused_alone is False
    assert runtime.music.paused is False
    assert runtime.music.paused_reason is None
    assert runtime.music.current is not None
    assert runtime.music.current.track_key == "live"


@pytest.mark.asyncio
async def test_ts_disconnect_records_an_alone_pause(runtime: AppRuntime) -> None:
    runtime.music.current = Track(track_key="live", platform="local", source="local", title="Live", artist="")
    await runtime._on_ipc_event({"event": "ts_disconnected"})
    assert runtime.music.paused is True
    assert runtime.music.paused_reason == "alone"
    assert runtime._radio_paused_alone is True


@pytest.mark.asyncio
async def test_playlist_load_persists_once(runtime: AppRuntime, monkeypatch) -> None:
    """Bug 4: a playlist load rewrites the whole queue file once per track."""
    music = runtime.music
    
    # Set up current track so play_now=False path is taken
    music.current = Track(track_key="now", platform="local", source="local", title="Now", artist="")
    
    # Track persist calls
    persist_calls = []
    original_persist = music._persist_queue
    
    def tracking_persist():
        persist_calls.append(True)
        return original_persist()
    
    monkeypatch.setattr(music, "_persist_queue", tracking_persist)
    
    # Create three tracks
    tracks = [
        Track(track_key="t1", platform="youtube", source="https://example.test/t1", title="Track 1", artist="Tester"),
        Track(track_key="t2", platform="youtube", source="https://example.test/t2", title="Track 2", artist="Tester"),
        Track(track_key="t3", platform="youtube", source="https://example.test/t3", title="Track 3", artist="Tester"),
    ]
    
    # Enqueue all three with play_now=False (should use persist=False internally)
    result = await runtime._enqueue_resolved_tracks(tracks, play_now=False)
    
    # Should have called _persist_queue exactly once after the loop
    assert len(persist_calls) == 1
    
    # All three tracks should be in the queue
    assert len(music.queue) == 3
    assert music.queue[0].track_key == "t1"
    assert music.queue[1].track_key == "t2"
    assert music.queue[2].track_key == "t3"
    
    # Result should be successful
    assert result.ok is True
