"""The upcoming queue has to still be there after the process is gone."""

from __future__ import annotations

from pathlib import Path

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
