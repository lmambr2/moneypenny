"""The upcoming queue has to still be there after the process is gone."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import LocalLibrary, MusicController, Track


def _track(key: str, title: str) -> Track:
    return Track(
        track_key=key,
        platform="youtube",
        source=f"https://example.test/{key}",
        title=title,
        artist="Tester",
    )


async def test_upcoming_queue_survives_a_new_controller(tmp_path: Path) -> None:
    db = Database(tmp_path / "music.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    lib = LocalLibrary(tmp_path / "music")
    first = MusicController(db, ipc, lib)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.enqueue(_track("b", "Beta"))
    db.close()

    db2 = Database(tmp_path / "music.db")
    try:
        second = MusicController(db2, ipc, lib)
        assert [track.track_key for track in second.queue] == ["a", "b"]
        assert [track.title for track in second.queue] == ["Alpha", "Beta"]
        assert [track.artist for track in second.queue] == ["Tester", "Tester"]
    finally:
        db2.close()


class _Ipc:
    def __init__(self) -> None:
        self.plays: list[str] = []

    async def play(self, track_id: str, source: str, **kwargs: object) -> None:
        self.plays.append(track_id)

    async def set_volume(self, volume: float) -> None:
        return None

    async def stop_playback(self) -> None:
        return None

    async def pause(self) -> None:
        return None

    async def resume(self) -> None:
        return None


def _controller(tmp_path: Path, ipc: _Ipc | None = None) -> tuple[Database, MusicController, _Ipc]:
    db = Database(tmp_path / "music.db")
    media = ipc or _Ipc()
    lib = LocalLibrary(tmp_path / "music")
    return db, MusicController(db, media, lib), media  # type: ignore[arg-type]


async def test_song_that_was_playing_is_next_after_a_reboot(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        second.recover_interrupted()
        assert [track.track_key for track in second.queue] == ["now", "a"]
        assert second.current is None
    finally:
        db2.close()


async def test_song_still_playing_is_not_queued_again(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    now = _track("now", "Now")
    first.current = now
    await first.enqueue(_track("a", "Alpha"))
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        second.current = now
        second.recover_interrupted()
        assert [track.track_key for track in second.queue] == ["a"]
    finally:
        db2.close()


async def test_saved_song_is_not_duplicated_when_it_is_already_next(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    now = _track("now", "Now")
    first.current = now
    await first.enqueue(now)
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        second.recover_interrupted()
        assert [track.track_key for track in second.queue] == ["now"]
    finally:
        db2.close()


async def test_reboot_starts_the_saved_song_when_nothing_is_playing(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        played = await second.resume_saved_queue()
        assert played is not None
        assert played.track_key == "now"
        assert ipc2.plays == ["now"]
        assert [track.track_key for track in second.queue] == ["a"]
        assert second.current is not None
        assert second.current.track_key == "now"
    finally:
        db2.close()


async def test_restart_does_not_replay_a_song_media_is_still_playing(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    now = _track("now", "Now")
    first.current = now
    await first.enqueue(_track("a", "Alpha"))
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        second.current = now
        played = await second.resume_saved_queue()
        assert played is None
        assert ipc2.plays == []
        assert [track.track_key for track in second.queue] == ["a"]
    finally:
        db2.close()


async def test_stop_forgets_the_saved_queue(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.stop()
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        second.recover_interrupted()
        assert list(second.queue) == []
        assert second.current is None
    finally:
        db2.close()


async def test_clear_queue_forgets_upcoming_tracks(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    now = _track("now", "Now")
    first.current = now
    await first.enqueue(_track("a", "Alpha"))
    first.clear_queue()
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        second.recover_interrupted()
        assert [track.track_key for track in second.queue] == ["now"]
    finally:
        db2.close()


async def test_remove_from_queue_is_still_gone_after_restart(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.enqueue(_track("b", "Beta"))
    first.remove_from_queue(1)
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        assert [track.track_key for track in second.queue] == ["b"]
    finally:
        db2.close()


def test_corrupt_queue_file_starts_empty(tmp_path: Path) -> None:
    (tmp_path / "music-queue.json").write_text("{", encoding="utf-8")
    db, controller, _ipc = _controller(tmp_path)
    try:
        assert list(controller.queue) == []
        assert controller.current is None
    finally:
        db.close()


async def test_paused_playback_is_restored_without_starting(tmp_path: Path) -> None:
    db, first, ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.pause()
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        played = await second.resume_saved_queue()
        assert played is None
        assert await second.resume_saved_queue() is None
        assert ipc2.plays == []
        assert [track.track_key for track in second.queue] == ["now", "a"]
        assert second.current is None
    finally:
        db2.close()
    assert ipc.plays == []


async def test_resume_starts_paused_queue_after_restart(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.pause()
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        played = await second.resume_saved_queue()
        assert played is None
        assert ipc2.plays == []
        resumed = await second.resume()
        assert resumed is True
        assert ipc2.plays == ["now"]
        assert second.current is not None
        assert second.current.track_key == "now"
    finally:
        db2.close()


async def test_adopted_live_track_is_not_forced_paused(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.pause()
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        second.current = _track("live", "Live")
        second.paused = False
        played = await second.resume_saved_queue()
        assert played is None
        assert second.paused is False
        assert ipc2.plays == []
    finally:
        db2.close()


async def test_stop_before_hello_does_not_resurrect(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        await second.stop()
        played = await second.resume_saved_queue()
        assert played is None
        assert ipc2.plays == []
        assert second.current is None
        assert list(second.queue) == []
    finally:
        db2.close()


async def test_memory_database_writes_no_queue_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    db = Database(":memory:")
    media = _Ipc()
    lib = LocalLibrary(tmp_path / "music")
    controller = MusicController(db, media, lib)  # type: ignore[arg-type]
    try:
        controller.current = _track("now", "Now")
        await controller.enqueue(_track("a", "Alpha"))
        assert (tmp_path / "music-queue.json").exists() is False
        assert [track.track_key for track in controller.queue] == ["a"]
    finally:
        db.close()


async def test_lone_surrogate_title_persists(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "bad\ud800title"))
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        assert [track.track_key for track in second.queue] == ["a"]
        assert all(ord(ch) < 0xD800 or ord(ch) > 0xDFFF for ch in second.queue[0].title)
    finally:
        db2.close()


async def test_alone_pause_reason_round_trips(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.enqueue(_track("a", "Alpha"))
    await first.pause(reason="alone")
    db.close()

    db2, second, ipc2 = _controller(tmp_path)
    try:
        played = await second.resume_saved_queue()
        assert played is None
        assert second.paused_reason == "alone"
        assert ipc2.plays == []
    finally:
        db2.close()


async def test_pause_reason_is_not_applied_until_the_queue_is_armed(tmp_path: Path) -> None:
    db, first, _ipc = _controller(tmp_path)
    first.current = _track("now", "Now")
    await first.pause(reason="alone")
    db.close()

    db2, second, _ipc2 = _controller(tmp_path)
    try:
        assert second.paused is False
        assert second.paused_reason is None
        assert second._saved_pause_reason == "alone"
        second.arm_saved_queue()
        assert second.paused is True
        assert second.paused_reason == "alone"
    finally:
        db2.close()


async def test_starting_playback_clears_a_stale_pause_reason(tmp_path: Path) -> None:
    db, music, ipc = _controller(tmp_path)
    try:
        music.paused = True
        music.paused_reason = "alone"
        await music._start_track(_track("now", "Now"))
        assert music.paused is False
        assert music.paused_reason is None
        assert ipc.plays == ["now"]
    finally:
        db.close()


async def test_user_queue_actions_drop_the_saved_song(tmp_path: Path) -> None:
    db, music, ipc = _controller(tmp_path)
    try:
        music._saved_current = _track("old", "Old")
        music.clear_queue()
        assert music._saved_current is None

        music._saved_current = _track("old", "Old")
        await music.enqueue(_track("new", "New"), play_now=True)
        assert music._saved_current is None
        assert ipc.plays == ["new"]
    finally:
        db.close()


async def test_unresolvable_tidal_track_does_not_halt_queue(tmp_path: Path) -> None:
    """Bug 1: play_next drops a track before the stream resolves, then halts."""
    db, music, ipc = _controller(tmp_path)
    
    # Assign a tidal object that has no resolve_stream_url or resolve_playback_url
    class BadTidal:
        pass
    
    music.tidal = BadTidal()
    
    bad_track = Track(
        track_key="tidal:999",
        platform="tidal",
        source="https://tidal.com/browse/track/999",
        title="",  # Empty title so YouTube fallback is skipped
        artist="",
    )
    good_track = _track("good", "Good Track")
    
    music.queue.append(bad_track)
    music.queue.append(good_track)
    
    await music.play_next()
    
    # The bad track should be dropped, the good track should play
    assert ipc.plays == [good_track.track_key]
    assert music.current is not None
    assert music.current.track_key == good_track.track_key
    assert len(music.queue) == 0
    
    db.close()


async def test_unresolvable_tidal_track_only_drops_itself(tmp_path: Path) -> None:
    """Bug 1 variant: if only the bad track is queued, it's dropped but queue is empty."""
    db, music, ipc = _controller(tmp_path)
    
    class BadTidal:
        pass
    
    music.tidal = BadTidal()
    
    bad_track = Track(
        track_key="tidal:999",
        platform="tidal",
        source="https://tidal.com/browse/track/999",
        title="",
        artist="",
    )
    
    music.queue.append(bad_track)
    
    result = await music.play_next()
    
    # play_next should return None (queue is empty after dropping bad track)
    assert result is None
    assert ipc.plays == []
    assert len(music.queue) == 0
    
    db.close()


async def test_queue_file_is_0600_and_fsynced(tmp_path: Path, monkeypatch) -> None:
    """Bug 2: queue file is not opened mode 0o600 and is not fsynced."""
    import os
    
    db, music, ipc = _controller(tmp_path)
    
    # Track fsync calls
    fsync_calls = []
    original_fsync = os.fsync
    
    def tracking_fsync(fd):
        fsync_calls.append(fd)
        return original_fsync(fd)
    
    monkeypatch.setattr(os, "fsync", tracking_fsync)
    
    music.current = _track("now", "Now")
    await music.enqueue(_track("a", "Alpha"))
    
    # Check that fsync was called
    assert len(fsync_calls) > 0
    
    # Check file permissions
    queue_path = tmp_path / "music-queue.json"
    assert queue_path.exists()
    
    mode = queue_path.stat().st_mode & 0o777
    assert mode == 0o600, f"Queue file should be 0600, got {oct(mode)}"
    
    # Check that the file contains the track title
    content = queue_path.read_text(encoding="utf-8")
    assert "Alpha" in content
    
    db.close()


async def test_nan_duration_sec_is_sanitized(tmp_path: Path) -> None:
    """Bug 3: NaN/Inf duration_sec should be sanitized to 0.0."""
    
    db, music, ipc = _controller(tmp_path)
    
    # Create a track with NaN duration
    bad_track = Track(
        track_key="bad",
        platform="youtube",
        source="https://example.test/bad",
        title="Bad Duration",
        artist="Tester",
        duration_sec=float("nan"),
    )
    
    # Save to queue file manually with NaN
    music.current = None
    music.queue.append(bad_track)
    music._persist_queue()
    
    # Read back the file - it should not contain NaN
    queue_path = tmp_path / "music-queue.json"
    content = queue_path.read_text(encoding="utf-8")
    assert "NaN" not in content, f"File should not contain NaN: {content}"
    assert "Infinity" not in content, f"File should not contain Infinity: {content}"
    
    # Reload and check duration is 0.0
    music.queue.clear()
    music.current = None
    music._load_queue()
    
    assert len(music.queue) == 1
    assert music.queue[0].duration_sec == 0.0
    
    db.close()


async def test_playlist_load_persists_once(tmp_path: Path, monkeypatch) -> None:
    """Bug 4: a playlist load rewrites the whole queue file once per track."""
    
    db, music, ipc = _controller(tmp_path)
    
    # Track persist calls
    persist_calls = []
    original_persist = music._persist_queue
    
    def tracking_persist():
        persist_calls.append(True)
        return original_persist()
    
    monkeypatch.setattr(music, "_persist_queue", tracking_persist)
    
    # Create multiple tracks
    tracks = [_track(f"track{i}", f"Track {i}") for i in range(3)]
    
    # Enqueue with persist=False (simulating playlist load behavior)
    for track in tracks:
        await music.enqueue(track, play_now=False, persist=False)
    
    # After enqueueing all tracks with persist=False, no persists should have happened
    assert len(persist_calls) == 0
    
    # Now manually persist once
    music._persist_queue()
    assert len(persist_calls) == 1
    
    # Check that all tracks are in the queue file
    queue_path = tmp_path / "music-queue.json"
    content = queue_path.read_text(encoding="utf-8")
    assert "Track 0" in content
    assert "Track 1" in content
    assert "Track 2" in content

    db.close()


async def test_play_next_keeps_the_track_until_the_stream_resolves(tmp_path: Path) -> None:
    """The track stays queued while the stream is resolving, then leaves once it starts."""
    db, music, ipc = _controller(tmp_path)
    track = _track("a", "Alpha")
    music.queue.append(track)
    seen: dict[str, bool] = {}

    async def _remember(started: Track, **kwargs: object) -> bool:
        seen["queued"] = any(item is started for item in music.queue)
        return await MusicController._start_track(music, started, **kwargs)

    music._start_track = _remember  # type: ignore[method-assign]
    played = await music.play_next()
    assert seen["queued"] is True
    assert played is not None and played.track_key == "a"
    assert ipc.plays == ["a"]
    assert list(music.queue) == []
    db.close()


def test_queue_save_finishes_a_short_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A one-byte os.write must not replace the queue with a partial file."""
    db, music, _ipc = _controller(tmp_path)
    real_write = os.write

    def _one_byte(fd: int, data: bytes) -> int:
        if not data:
            return 0
        return real_write(fd, data[:1])

    monkeypatch.setattr(os, "write", _one_byte)
    music.queue.append(_track("a", "Alpha"))
    music._persist_queue()
    content = (tmp_path / "music-queue.json").read_text(encoding="utf-8")
    assert "Alpha" in content
    db.close()
