"""Mocked fail-open tests for Spotify oEmbed, Tidal stream URL safety, and LRCLIB."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from moneypenny.music import (
    TidalSessionManager,
    Track,
    fetch_lyrics,
    resolve_spotify_or_tidal,
)


def _make_async_client(handler):
    real_async_client = httpx.AsyncClient

    def _make_client(**kw: Any) -> httpx.AsyncClient:
        return real_async_client(transport=httpx.MockTransport(handler), **kw)

    return _make_client


@pytest.mark.asyncio
async def test_spotify_oembed_happy_path_passes_title_to_local_or_yt() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.spotify.com"
        return httpx.Response(200, json={"title": "Starlight"})

    mock_resolve = AsyncMock(
        return_value=Track("youtube:starlight", "youtube", "https://www.youtube.com/watch?v=x", "Starlight")
    )
    with (
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)),
        patch("moneypenny.music._resolve_title_artist_local_or_yt", mock_resolve),
    ):
        tr = await resolve_spotify_or_tidal(
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
        )

    assert tr is not None and tr.title == "Starlight"
    mock_resolve.assert_awaited()
    args, _kwargs = mock_resolve.call_args
    assert args[0] == "Starlight"
    assert args[1] == ""


@pytest.mark.asyncio
async def test_spotify_oembed_http_500_returns_none_without_local_or_yt() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    mock_resolve = AsyncMock()
    with (
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)),
        patch("moneypenny.music._resolve_title_artist_local_or_yt", mock_resolve),
    ):
        assert await resolve_spotify_or_tidal(
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
        ) is None

    mock_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_spotify_oembed_connect_error_returns_none_without_local_or_yt() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    mock_resolve = AsyncMock()
    with (
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)),
        patch("moneypenny.music._resolve_title_artist_local_or_yt", mock_resolve),
    ):
        assert await resolve_spotify_or_tidal(
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
        ) is None

    mock_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_spotify_oembed_timeout_returns_none_without_local_or_yt() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("boom")

    mock_resolve = AsyncMock()
    with (
        patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)),
        patch("moneypenny.music._resolve_title_artist_local_or_yt", mock_resolve),
    ):
        assert await resolve_spotify_or_tidal(
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
        ) is None

    mock_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_tidal_resolve_stream_url_safe_returns_url() -> None:
    mgr = TidalSessionManager(session_file=None)
    with (
        patch.object(TidalSessionManager, "effective_bridge_url", return_value=""),
        patch.object(TidalSessionManager, "_resolve_stream_url_sync", return_value="https://example.com/audio.flac"),
        patch("moneypenny.music.is_safe_public_url_async", AsyncMock(return_value=True)),
    ):
        assert await mgr.resolve_stream_url(123, tidal_token="", tidal_refresh_token="") == "https://example.com/audio.flac"


@pytest.mark.asyncio
async def test_tidal_resolve_stream_url_unsafe_returns_none() -> None:
    mgr = TidalSessionManager(session_file=None)
    with (
        patch.object(TidalSessionManager, "effective_bridge_url", return_value=""),
        patch.object(TidalSessionManager, "_resolve_stream_url_sync", return_value="https://example.com/audio.flac"),
        patch("moneypenny.music.is_safe_public_url_async", AsyncMock(return_value=False)),
    ):
        assert await mgr.resolve_stream_url(123, tidal_token="", tidal_refresh_token="") is None


@pytest.mark.asyncio
async def test_tidal_resolve_stream_url_missing_token_returns_none_without_network() -> None:
    mgr = TidalSessionManager(session_file=None)
    with (
        patch.object(TidalSessionManager, "effective_bridge_url", return_value=""),
        patch("moneypenny.music.is_safe_public_url_async", AsyncMock(return_value=True)),
    ):
        assert await mgr.resolve_stream_url(123, tidal_token="", tidal_refresh_token="") is None


@pytest.mark.asyncio
async def test_lrclib_fetch_lyrics_plain_lyrics_returns_stripped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"plainLyrics": "  hello  "})

    with patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)):
        assert await fetch_lyrics("Track", "Artist") == "hello"


@pytest.mark.asyncio
async def test_lrclib_fetch_lyrics_http_404_returns_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)):
        assert await fetch_lyrics("Track", "Artist") is None


@pytest.mark.asyncio
async def test_lrclib_fetch_lyrics_empty_lyrics_returns_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"plainLyrics": "", "syncedLyrics": ""})

    with patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)):
        assert await fetch_lyrics("Track", "Artist") is None


@pytest.mark.asyncio
async def test_lrclib_fetch_lyrics_timeout_returns_none_without_raise() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("boom")

    with patch("moneypenny.music.httpx.AsyncClient", side_effect=_make_async_client(handler)):
        assert await fetch_lyrics("Track", "Artist") is None
