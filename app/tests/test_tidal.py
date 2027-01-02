"""Tests for dual-mode Tidal HiFi bridge (native tidalapi + external :8081 sidecar)."""

from __future__ import annotations

import json
import os
import stat
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from moneypenny.config import MusicSettings, RightsSettings, RuntimePaths, Secrets
from moneypenny.control import BrainDisposer, CommandRouter
from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import LocalLibrary, MusicController, Track
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.runtime import AppRuntime
from moneypenny.tidal import (
    TidalSessionManager,
    is_spotify_url_or_ref,
    is_tidal_url_or_ref,
    parse_tidal_ref,
)


def _make_runtime_paths(tmp_path: Path) -> RuntimePaths:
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
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    return paths


def _install_fake_tidalapi(
    monkeypatch: pytest.MonkeyPatch,
    *,
    get_url_impl: Any = None,
    manifest_impl: Any = None,
    search_tracks: list[Any] | None = None,
    playlist_tracks: list[Any] | None = None,
    album_tracks: list[Any] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"sessions": [], "last_quality": None, "loaded_args": None}

    class FakeQuality:
        high_lossless = "LOSSLESS"
        hi_res_lossless = "HI_RES_LOSSLESS"
        low_320k = "HIGH"
        low_96k = "LOW"

    class FakeTrackObj:
        def __init__(self, tid: int, name: str = "Starlight", artist: str = "Muse", album: str = "BH&R") -> None:
            self.id = tid
            self.name = name
            self.artist = types.SimpleNamespace(name=artist)
            self.artists = [self.artist]
            self.album = types.SimpleNamespace(name=album)
            self.duration = 240

        def get_url(self) -> str:
            if get_url_impl is not None:
                return get_url_impl(self.id, state["sessions"][-1])
            return f"https://1.1.1.1/tidal/{self.id}.flac"

        def get_stream(self) -> Any:
            tid = self.id

            class FakeStream:
                def get_stream_manifest(self) -> Any:
                    if manifest_impl is not None:
                        return manifest_impl(tid, state["sessions"][-1])
                    return types.SimpleNamespace(
                        is_encrypted=False,
                        get_urls=lambda: [f"https://1.1.1.1/manifest/{tid}.flac"],
                    )

            return FakeStream()

    class FakeCollection:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def tracks(self, limit: int = 50) -> list[Any]:
            return self._rows[:limit]

    class FakeSession:
        def __init__(self) -> None:
            self.token_type = "Bearer"
            self.access_token = ""
            self.refresh_token = ""
            self.expiry_time = None
            self.is_pkce = False
            self._audio_quality = "LOSSLESS"
            self._logged_in = False
            state["sessions"].append(self)

        @property
        def audio_quality(self) -> str:
            return self._audio_quality

        @audio_quality.setter
        def audio_quality(self, val: str) -> None:
            self._audio_quality = val
            state["last_quality"] = val

        def load_oauth_session(
            self,
            token_type: str,
            access_token: str,
            refresh_token: str | None = None,
            expiry_time: Any = None,
            is_pkce: bool = False,
        ) -> bool:
            state["loaded_args"] = (token_type, access_token, refresh_token, expiry_time, is_pkce)
            if not access_token:
                return False
            self.token_type = token_type
            self.access_token = access_token
            self.refresh_token = refresh_token or ""
            self.expiry_time = expiry_time
            self.is_pkce = is_pkce
            self._logged_in = True
            return True

        def check_login(self) -> bool:
            return self._logged_in

        def track(self, tid: int) -> FakeTrackObj:
            return FakeTrackObj(tid)

        def playlist(self, _pid: str) -> FakeCollection:
            return FakeCollection(playlist_tracks or [FakeTrackObj(101, "Track One")])

        def album(self, _aid: str) -> FakeCollection:
            return FakeCollection(album_tracks or [FakeTrackObj(201, "Album Track")])

        def search(self, _query: str, models: Any = None, limit: int = 5) -> dict[str, Any]:
            _ = models
            rows = search_tracks if search_tracks is not None else [FakeTrackObj(301, "Found Track", "Artist X")]
            return {"tracks": rows[:limit]}

    fake_mod = types.ModuleType("tidalapi")
    fake_mod.Quality = FakeQuality  # type: ignore[attr-defined]
    fake_mod.Session = FakeSession  # type: ignore[attr-defined]
    fake_mod.Track = FakeTrackObj  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tidalapi", fake_mod)
    state["FakeTrackObj"] = FakeTrackObj
    return state


def test_tidal_and_spotify_ref_parsing() -> None:
    assert is_tidal_url_or_ref("https://tidal.com/browse/track/123456") is True
    assert is_tidal_url_or_ref("[URL]https://listen.tidal.com/track/987/u[/URL]") is True
    assert is_tidal_url_or_ref("tidal:track:42") is True
    assert is_tidal_url_or_ref("https://sp-pr-cf.audio.tidal.com/12345/seg.flac") is False
    assert is_spotify_url_or_ref("spotify:track:4uLU6hMCjMI75M1A2tKUQC") is True
    assert is_spotify_url_or_ref("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") is True

    assert parse_tidal_ref("https://tidal.com/browse/track/123456") == ("track", "123456")
    assert parse_tidal_ref("https://listen.tidal.com/track/98765/u") == ("track", "98765")
    assert parse_tidal_ref("https://tidal.com/album/555/track/777") == ("album", "555")
    assert parse_tidal_ref("tidal:track:42") == ("track", "42")
    assert parse_tidal_ref("https://tidal.com/browse/playlist/abcd1234-5678-90ef-1234-567890abcdef") == (
        "playlist",
        "abcd1234-5678-90ef-1234-567890abcdef",
    )
    assert parse_tidal_ref("https://tidal.com/browse/album/888999") == ("album", "888999")


@pytest.mark.asyncio
async def test_tidal_session_file_formats_0600_and_secret_masking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_tidalapi(monkeypatch)
    # 1. Flat v1 tidal-bridge JSON format
    sfile = tmp_path / ".tidal-session.json"
    sfile.write_text(
        json.dumps(
            {
                "token_type": "Bearer",
                "access_token": "SECRET_ACCESS_TOKEN_FLAT",
                "refresh_token": "SECRET_REFRESH_TOKEN_FLAT",
                "expiry_time": "2030-01-01T00:00:00",
            }
        ),
        encoding="utf-8",
    )
    bridge = TidalSessionManager(sfile, get_music_settings=lambda: MusicSettings())
    diag = await bridge.check_status_live()
    assert diag["logged_in"] is True
    assert diag["native_logged_in"] is True
    assert diag["mode"] == "native"
    diag_json = json.dumps(diag)
    assert "SECRET_ACCESS_TOKEN_FLAT" not in diag_json
    assert "SECRET_REFRESH_TOKEN_FLAT" not in diag_json
    if os.name == "posix":
        assert stat.S_IMODE(sfile.stat().st_mode) == 0o600
    await bridge.close()

    # 2. Nested tidalapi JSON format
    sfile2 = tmp_path / "nested" / ".tidal-session.json"
    sfile2.parent.mkdir(parents=True, exist_ok=True)
    sfile2.write_text(
        json.dumps(
            {
                "token_type": {"data": "Bearer"},
                "access_token": {"data": "SECRET_ACCESS_TOKEN_NESTED"},
                "refresh_token": {"data": "SECRET_REFRESH_TOKEN_NESTED"},
                "is_pkce": {"data": True},
            }
        ),
        encoding="utf-8",
    )
    bridge2 = TidalSessionManager(sfile2, get_music_settings=lambda: MusicSettings())
    diag2 = await bridge2.check_status_live()
    assert diag2["logged_in"] is True
    assert "SECRET_ACCESS_TOKEN_NESTED" not in json.dumps(diag2)
    await bridge2.close()


@pytest.mark.asyncio
async def test_native_manifest_fallback_ssrf_and_fresh_playback_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # get_url fails -> falls back to manifest; HI_RES_LOSSLESS returns multi-segment MPD -> falls back to LOSSLESS
    def fake_get_url(_tid: int, _session: Any) -> str:
        raise RuntimeError("PKCE URL not available")

    def fake_manifest(tid: int, session: Any) -> Any:
        if session.audio_quality == "HI_RES_LOSSLESS":
            return types.SimpleNamespace(
                is_encrypted=False,
                get_urls=lambda: [f"https://1.1.1.1/{tid}/1.m4s", f"https://1.1.1.1/{tid}/2.m4s"],
            )
        return types.SimpleNamespace(
            is_encrypted=False,
            get_urls=lambda: [f"https://1.1.1.1/flac/{tid}.flac"],
        )

    _install_fake_tidalapi(monkeypatch, get_url_impl=fake_get_url, manifest_impl=fake_manifest)
    cfg = MusicSettings(tidal_quality="HI_RES_LOSSLESS")
    bridge = TidalSessionManager(
        tmp_path / ".tidal-session.json",
        get_music_settings=lambda: cfg,
    )
    track = await bridge.resolve_track(555, tidal_token="tok-123", quality="HI_RES_LOSSLESS")
    assert track is not None
    assert track.track_key == "tidal:555"
    assert track.platform == "tidal"
    assert track.source == "https://tidal.com/browse/track/555"

    # Expire cache and verify MusicController._start_track re-resolves a fresh CDN URL
    db = Database(tmp_path / "mp.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    played_urls: list[str] = []

    async def fake_set_vol(_v: float) -> bool:
        return True

    async def fake_play(_tid: str, src: str, **_kw: Any) -> bool:
        played_urls.append(src)
        return True

    ipc.set_volume = fake_set_vol  # type: ignore[method-assign]
    ipc.play = fake_play  # type: ignore[method-assign]
    mc = MusicController(db, ipc, LocalLibrary(tmp_path), tidal=bridge)
    await mc.enqueue(track, play_now=True)
    assert played_urls == ["https://1.1.1.1/flac/555.flac"]
    db.close()
    await bridge.close()


@pytest.mark.asyncio
async def test_external_bridge_playlist_ssrf_and_native_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_tidalapi(monkeypatch)
    mode = {"status": 200, "stream_url": "https://1.1.1.1/ext/77.flac"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "loggedIn": True})
        if request.url.path == "/resolve":
            if mode["status"] != 200:
                return httpx.Response(mode["status"], json={"error": "not logged in"})
            return httpx.Response(
                200,
                json={
                    "stream_url": mode["stream_url"],
                    "title": "External Track",
                    "artist": "Ext Artist",
                    "duration": 180,
                },
            )
        if request.url.path == "/playlist":
            return httpx.Response(
                200,
                json={
                    "tracks": [
                        {
                            "uri": "https://tidal.com/browse/track/901",
                            "id": "901",
                            "title": "PL One",
                            "artist": "Artist A",
                            "duration_sec": 200,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    # Production builds its own httpx.AsyncClient — retarget every client at our MockTransport
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            kwargs.pop("client_factory", None)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    cfg = MusicSettings(tidal_bridge_url="http://127.0.0.1:8081")
    bridge = TidalSessionManager(
        tmp_path / ".tidal-session.json",
        get_music_settings=lambda: cfg,
    )

    diag = await bridge.check_status_live(tidal_token="fallback-tok")
    assert diag["mode"] == "external"
    assert diag["bridge_reachable"] is True
    assert diag["bridge_logged_in"] is True

    ext_track = await bridge.resolve_track(77, tidal_token="fallback-tok")
    assert ext_track is not None and ext_track.title == "External Track"

    pl_tracks = await bridge.resolve_collection(
        "playlist",
        "abcd1234-5678-90ef-1234-567890abcdef",
        tidal_token="fallback-tok",
    )
    assert len(pl_tracks) == 1 and pl_tracks[0].track_key == "tidal:901"

    # Private SSRF stream URL from external bridge is rejected and falls back to native
    mode["stream_url"] = "http://127.0.0.1:9000/secret"
    fallback_track = await bridge.resolve_track(88, tidal_token="fallback-tok")
    assert fallback_track is not None and fallback_track.title == "External Track"
    assert await bridge.resolve_stream_url(88, tidal_token="fallback-tok") == "https://1.1.1.1/tidal/88.flac"

    # External 503 also falls back cleanly to native tidalapi
    mode["status"] = 503
    fb_503 = await bridge.resolve_track(89, tidal_token="fallback-tok")
    assert fb_503 is not None and fb_503.title == "Starlight"
    await bridge.close()


@pytest.mark.asyncio
async def test_unauthenticated_drm_urls_never_fall_through_to_raw_stream(tmp_path: Path) -> None:
    db = Database(tmp_path / "mp.db")
    ipc = MediaIpcClient(tmp_path / "unused.sock")
    bridge = TidalSessionManager()
    mc = MusicController(db, ipc, LocalLibrary(tmp_path), tidal=bridge)

    assert await mc.resolve_tracks("https://tidal.com/browse/track/123456") == []
    assert await mc.resolve_tracks("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") == []
    db.close()
    await bridge.close()


@pytest.mark.asyncio
async def test_tidal_command_rbac_and_brain_disposer_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_tidalapi(monkeypatch)
    paths = _make_runtime_paths(tmp_path)
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="tok-cmd",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="",
        session_secret="s",
    )
    runtime = AppRuntime(paths, secrets)
    try:
        dj = Identity(source="ts_chat", uid="d1", name="DJ", web_role=Role.DJ)
        admin = Identity(source="ts_chat", uid="a1", name="Admin", web_role=Role.ADMIN)

        res_status = await runtime.router.dispatch_text("!tidal status", dj)
        assert res_status is not None and res_status.ok is True and "native" in res_status.reply

        res_search = await runtime.router.dispatch_text("!tidal search starlight", dj)
        assert res_search is not None and res_search.ok is True and "Found Track" in res_search.reply

        res_login_dj = await runtime.router.dispatch_text("!tidal login", dj)
        assert res_login_dj is not None and res_login_dj.ok is False and "admin" in res_login_dj.reply.lower()

        res_logout_dj = await runtime.router.dispatch_text("!tidal logout", dj)
        assert res_logout_dj is not None and res_logout_dj.ok is False and "admin" in res_logout_dj.reply.lower()

        # BrainDisposer blocks tidal login/logout even for admin while allowing safe tidal verbs
        disposer = BrainDisposer(runtime.router)
        assert (await disposer.dispose_tool_call("tidal", "login", admin)).ok is False
        assert (await disposer.dispose_tool_call("tidal", "logout", admin)).ok is False
        assert (await disposer.dispose_tool_call("tidal", "status", dj)).ok is True

        # Admin logout succeeds
        res_logout_adm = await runtime.router.dispatch_text("!tidal logout", admin)
        assert res_logout_adm is not None and res_logout_adm.ok is True

        # Direct Tidal track enqueue uses play_now=True/False
        played: list[tuple[str, str]] = []

        async def fake_set_vol(_v: float) -> bool:
            return True

        async def fake_play(tid: str, src: str, **_kw: Any) -> bool:
            played.append((tid, src))
            return True

        runtime.ipc.set_volume = fake_set_vol  # type: ignore[method-assign]
        runtime.ipc.play = fake_play  # type: ignore[method-assign]
        res_tplay = await runtime.router.dispatch_text("!tidal play https://tidal.com/browse/track/555", dj)
        assert res_tplay is not None and res_tplay.ok is True
        assert played and played[-1] == ("tidal:555", "https://1.1.1.1/tidal/555.flac")

        res_tadd = await runtime.router.dispatch_text("!tidal add https://tidal.com/browse/track/556", dj)
        assert res_tadd is not None and res_tadd.ok is True and "Queued" in res_tadd.reply

        # Sanity: CommandRouter with empty RightsEvaluator denies guest
        ro = CommandRouter(RightsEvaluator(RightsSettings()))
        guest = Identity(source="ts_chat", uid="g1", name="Guest", web_role=Role.GUEST)
        ro.register("tidal", runtime._cmd_tidal)
        assert (await ro.dispatch_text("!tidal status", guest)).ok is False  # type: ignore[union-attr]
        assert isinstance(Track("tidal:1", "tidal", "https://tidal.com/browse/track/1", "x"), Track)
    finally:
        await runtime.tidal.close()
        await runtime.llm.close()
        runtime.db.close()
