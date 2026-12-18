"""Tests for Twitter/X URL unwrapping, normalization, yt-dlp resolution, and fxtwitter fallback."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from moneypenny import music as music_mod
from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import (
    LocalLibrary,
    MusicController,
    normalize_x_twitter_url,
    resolve_youtube,
    unwrap_chat_url,
)


def test_unwrap_chat_url_and_normalize_x_twitter_url() -> None:
    assert unwrap_chat_url("[URL]https://x.com/i/status/2133750658230878334[/URL]") == (
        "https://x.com/i/status/2133750658230878334"
    )
    assert unwrap_chat_url("[url=https://x.com/u/status/123?s=20]link[/url]") == (
        "https://x.com/u/status/123?s=20"
    )
    assert unwrap_chat_url("<https://twitter.com/u/status/123>") == "https://twitter.com/u/status/123"

    assert (
        normalize_x_twitter_url("https://twitter.com/mariachong/status/2133750658230878334?s=20&t=abc")
        == "https://x.com/mariachong/status/2133750658230878334"
    )
    assert (
        normalize_x_twitter_url("https://mobile.x.com/i/web/status/2133750658230878334")
        == "https://x.com/i/status/2133750658230878334"
    )
    assert (
        normalize_x_twitter_url("https://fxtwitter.com/user/status/1790637656616943991")
        == "https://x.com/user/status/1790637656616943991"
    )
    assert (
        normalize_x_twitter_url("https://d.fxtwitter.com/user/status/1790637656616943991/video/2")
        == "https://x.com/user/status/1790637656616943991/video/2"
    )
    assert (
        normalize_x_twitter_url("https://vxtwitter.com/user/status/1790637656616943991")
        == "https://x.com/user/status/1790637656616943991"
    )
    assert (
        normalize_x_twitter_url("https://fixupx.com/user/status/1790637656616943991")
        == "https://x.com/user/status/1790637656616943991"
    )
    assert (
        normalize_x_twitter_url("https://fixvx.com/user/status/1790637656616943991")
        == "https://x.com/user/status/1790637656616943991"
    )
    # t.co shortlinks stay intact for yt-dlp / redirect expansion
    assert normalize_x_twitter_url("https://t.co/abc123XYZ") == "https://t.co/abc123XYZ"


class _FakeProc:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


@pytest.mark.asyncio
async def test_resolve_query_x_twitter_uses_ytdlp_and_avoids_youtube_id_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []
    payload = {
        "id": "2133623720094703616",
        "display_id": "2133750658230878334",
        "extractor": "twitter",
        "extractor_key": "Twitter",
        "title": "Maria Chong - John Rhys-Davies (Gimli from LOTR) would have made an excellent Aslan",
        "uploader": "Maria Chong",
        "uploader_id": "mariachong",
        "duration": 110.4,
        "webpage_url": "https://x.com/i/status/2133750658230878334",
        "url": "https://video.twimg.com/ext_tw_video/2133623720094703616/pu/pl/test.m3u8",
    }

    async def fake_subproc(*args: Any, **_kwargs: Any) -> _FakeProc:
        calls.append(args)
        return _FakeProc(0, (json.dumps(payload) + "\n").encode("utf-8"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subproc)

    db = Database(tmp_path / "music.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    lib = LocalLibrary(tmp_path / "music")
    mc = MusicController(db, ipc, lib)
    try:
        track = await mc.resolve_query(
            "[URL]https://x.com/mariachong/status/2133750658230878334?s=20[/URL]",
            requested_by="Graf Cyril Valdar",
        )
        assert track is not None
        assert track.platform == "x"
        assert track.track_key == "x:2133623720094703616"
        assert track.source == "https://x.com/mariachong/status/2133750658230878334"
        assert "youtube.com" not in track.source
        assert track.title == "John Rhys-Davies (Gimli from LOTR) would have made an excellent Aslan"
        assert track.artist == "Maria Chong"
        assert track.album == "X (Twitter)"
        assert track.duration_sec == pytest.approx(110.4)
        assert len(calls) == 1
        assert calls[0][-1] == "https://x.com/mariachong/status/2133750658230878334"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_resolve_youtube_handles_tco_and_embedded_youtube_in_tweet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tco_payload = {
        "id": "1790637589910654976",
        "display_id": "1790637656616943991",
        "extractor": "twitter",
        "title": "Historic Vids - One of the most intense moments in history",
        "uploader": "Historic Vids",
        "duration": 15.5,
        "webpage_url": "https://twitter.com/historyinmemes/status/1790637656616943991",
        "url": "https://video.twimg.com/amplify_video/1790637589910654976/pl/test.m3u8",
    }

    async def fake_tco(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc(0, (json.dumps(tco_payload) + "\n").encode("utf-8"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_tco)
    t_x = await resolve_youtube("https://t.co/Zgzhvix8ES", requested_by="Pilot")
    assert t_x is not None
    assert t_x.platform == "x"
    assert t_x.source == "https://x.com/historyinmemes/status/1790637656616943991"

    yt_embed_payload = {
        "id": "dQw4w9WgXcQ",
        "extractor": "youtube",
        "title": "Embedded YouTube Video",
        "uploader": "Channel",
        "duration": 212.0,
        "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    }

    async def fake_yt(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc(0, (json.dumps(yt_embed_payload) + "\n").encode("utf-8"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_yt)
    t_yt = await resolve_youtube("https://x.com/someuser/status/654001591733886977", requested_by="Pilot")
    assert t_yt is not None
    assert t_yt.platform == "youtube"
    assert t_yt.track_key == "youtube:dQw4w9WgXcQ"
    assert t_yt.source == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.mark.asyncio
async def test_resolve_x_twitter_fxtwitter_fallback_and_ssrf_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_ytdlp(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc(1, b"", b"ERROR: NSFW tweet requires authentication")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_ytdlp)

    async def allow_public(url: str, **_kwargs: Any) -> bool:
        return url.startswith("https://video.twimg.com/")

    monkeypatch.setattr(music_mod, "is_safe_public_url_async", allow_public)

    def ok_transport(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.fxtwitter.com/status/2133750658230878334"
        return httpx.Response(
            200,
            json={
                "tweet": {
                    "text": "Fallback clip https://t.co/abc",
                    "author": {"name": "Maria Chong", "screen_name": "mariachong"},
                    "media": {
                        "videos": [
                            {
                                "url": "https://video.twimg.com/ext_tw_video/2133/vid/avc1/1280x720/clip.mp4",
                                "duration": 42.5,
                            }
                        ]
                    },
                }
            },
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        music_mod.httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(ok_transport), **kw),
    )

    track = await resolve_youtube("https://x.com/mariachong/status/2133750658230878334", requested_by="Pilot")
    assert track is not None
    assert track.platform == "x"
    assert track.track_key == "x:2133750658230878334"
    assert track.source == "https://video.twimg.com/ext_tw_video/2133/vid/avc1/1280x720/clip.mp4"
    assert track.title == "Fallback clip"
    assert track.artist == "Maria Chong"
    assert track.duration_sec == pytest.approx(42.5)

    # SSRF guard: reject non-twimg.com URL returned by fxtwitter API
    def bad_host_transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "tweet": {
                    "text": "Bad host",
                    "author": {"name": "Attacker"},
                    "media": {"videos": [{"url": "http://127.0.0.1:11434/secret.mp4", "duration": 10.0}]},
                }
            },
        )

    monkeypatch.setattr(
        music_mod.httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(bad_host_transport), **kw),
    )
    blocked = await resolve_youtube("https://x.com/mariachong/status/2133750658230878334")
    assert blocked is None


@pytest.mark.asyncio
async def test_resolve_query_preserves_youtube_and_direct_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def allow_public(_url: str, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(music_mod, "is_safe_public_url_async", allow_public)

    db = Database(tmp_path / "music.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    lib = LocalLibrary(tmp_path / "music")
    mc = MusicController(db, ipc, lib)
    try:
        stream_track = await mc.resolve_query("https://radio.example.com/live.ogg", requested_by="Pilot")
        assert stream_track is not None
        assert stream_track.platform == "stream"
        assert stream_track.source == "https://radio.example.com/live.ogg"
        assert stream_track.title == "live.ogg"

        yt_payload = {
            "id": "hLOheGDwD_0",
            "extractor": "youtube",
            "title": "Demo Track",
            "uploader": "Demo Artist",
            "duration": 180.0,
            "webpage_url": "https://www.youtube.com/watch?v=hLOheGDwD_0",
        }

        async def fake_yt(*_args: Any, **_kwargs: Any) -> _FakeProc:
            return _FakeProc(0, (json.dumps(yt_payload) + "\n").encode("utf-8"))

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_yt)
        yt_track = await mc.resolve_query("https://youtu.be/hLOheGDwD_0", requested_by="Pilot")
        assert yt_track is not None
        assert yt_track.platform == "youtube"
        assert yt_track.track_key == "youtube:hLOheGDwD_0"
        assert yt_track.source == "https://www.youtube.com/watch?v=hLOheGDwD_0"
    finally:
        db.close()
