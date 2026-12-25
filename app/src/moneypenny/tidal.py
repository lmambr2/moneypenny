"""Dual-mode Tidal HiFi bridge: native in-process `tidalapi` + optional external `:8081` sidecar.

Security & reliability guarantees:
- Secrets (OAuth access/refresh tokens) live exclusively in a `0600` session file under `DATA_DIR`
  (or `TIDAL_SESSION_FILE`) or `TIDAL_TOKEN` env/LoadCredential — NEVER in SQLite or HTTP responses.
- Every resolved stream URL is validated by `is_safe_public_url_async` before reaching `ffmpeg`.
- Stream URLs are cached briefly in memory (240 s) and freshly re-resolved at playback time so
  queued and playlist tracks never expire on stale CDN signatures.
- Unauthenticated `tidal.com` / `spotify.com` links never fall through to raw HTML streaming.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import html
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

import httpx

from moneypenny.config import MusicSettings

if TYPE_CHECKING:
    from moneypenny.music import Track

log = logging.getLogger(__name__)

TIDAL_HOSTS = {"tidal.com", "www.tidal.com", "listen.tidal.com", "embed.tidal.com"}
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.com", "www.spotify.com"}
_TIDAL_CDN_SUFFIXES = (".audio.tidal.com", ".resources.tidal.com")
_STREAM_CACHE_TTL_SEC = 240.0

_QUALITY_ATTR_MAP: dict[str, str] = {
    "LOSSLESS": "high_lossless",
    "HIGH": "low_320k",
    "LOW": "low_96k",
    "HI_RES_LOSSLESS": "hi_res_lossless",
    "HI_RES": "hi_res_lossless",
}

_TS_BBCODE_URL_RE = re.compile(r"^\[url=(https?://[^\]\s]+)\](.*?)\[/url\]$", re.IGNORECASE | re.DOTALL)
_TS_BBCODE_SIMPLE_URL_RE = re.compile(r"^\[url\](https?://[^\[\]\s]+)\[/url\]$", re.IGNORECASE)
_ANGLE_URL_RE = re.compile(r"^<(https?://[^>\s]+)>$")

_TIDAL_TRACK_RE = re.compile(
    r"(?:^tidal:track:(\d+)$)|(?:/(?:album/\d+/)?tracks?/(\d+)(?:/|$))",
    re.IGNORECASE,
)
_TIDAL_PLAYLIST_RE = re.compile(
    r"(?:^tidal:playlist:([0-9a-fA-F-]{8,})$)|(?:/playlists?/([0-9a-fA-F-]{8,})(?:/|$))",
    re.IGNORECASE,
)
_TIDAL_ALBUM_RE = re.compile(
    r"(?:^tidal:album:(\d+)$)|(?:/albums?/(\d+)(?:/|$))",
    re.IGNORECASE,
)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_TITLE_ALT_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _unwrap_ref(raw: str) -> str:
    s = raw.strip()
    if m := _TS_BBCODE_URL_RE.match(s):
        return m.group(1).strip()
    if m := _TS_BBCODE_SIMPLE_URL_RE.match(s):
        return m.group(1).strip()
    if m := _ANGLE_URL_RE.match(s):
        return m.group(1).strip()
    return s


def _safe_host(url: str) -> tuple[str, str]:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return "", ""
    if parsed.scheme not in ("http", "https"):
        return "", ""
    return (parsed.hostname or "").strip().lower().rstrip("."), parsed.path or ""


def is_tidal_url_or_ref(raw: str) -> bool:
    """Return True for Tidal page/browse/embed URLs or `tidal:` URIs (excluding audio CDN hosts)."""
    s = _unwrap_ref(raw)
    if not s:
        return False
    if s.lower().startswith("tidal:"):
        return True
    host, _ = _safe_host(s)
    if not host:
        return False
    if host.endswith(_TIDAL_CDN_SUFFIXES):
        return False
    return host in TIDAL_HOSTS or host.endswith(".tidal.com")


def is_spotify_url_or_ref(raw: str) -> bool:
    """Return True for Spotify URLs or `spotify:` URIs."""
    s = _unwrap_ref(raw)
    if not s:
        return False
    if s.lower().startswith("spotify:"):
        return True
    host, _ = _safe_host(s)
    if not host:
        return False
    return host in SPOTIFY_HOSTS or host.endswith(".spotify.com")


def parse_tidal_ref(raw: str) -> tuple[Literal["track", "album", "playlist"], str] | None:
    """Extract `("track"|"album"|"playlist", id)` from a Tidal URL or `tidal:` URI."""
    s = _unwrap_ref(raw)
    if not s:
        return None
    if s.lower().startswith("tidal:"):
        target = s
    elif is_tidal_url_or_ref(s):
        _, target = _safe_host(s)
    else:
        return None

    if m := _TIDAL_TRACK_RE.search(target):
        tid = m.group(1) or m.group(2)
        if tid:
            return "track", tid
    if m := _TIDAL_PLAYLIST_RE.search(target):
        pid = m.group(1) or m.group(2)
        if pid:
            return "playlist", pid
    if m := _TIDAL_ALBUM_RE.search(target):
        aid = m.group(1) or m.group(2)
        if aid:
            return "album", aid
    return None


def _clean_tidal_page_title(raw_title: str) -> str:
    title = html.unescape(raw_title).strip()
    title = re.sub(r"\s*\|\s*TIDAL\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+on\s+TIDAL\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*-\s*song and lyrics by\s+", " - ", title, flags=re.IGNORECASE)
    return " ".join(title.split()).strip()


def _extract_field(raw_val: Any) -> Any:
    if isinstance(raw_val, dict) and "data" in raw_val:
        return raw_val["data"]
    return raw_val


def _validate_bridge_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or not parsed.hostname:
        return ""
    return cleaned


def _track_artist_name(t: Any) -> str:
    artist = getattr(t, "artist", None)
    if artist is not None and getattr(artist, "name", None):
        return str(artist.name)
    artists = getattr(t, "artists", None) or []
    if artists and getattr(artists[0], "name", None):
        return str(artists[0].name)
    return "Tidal"


def _track_album_name(t: Any) -> str:
    album = getattr(t, "album", None)
    if album is not None and getattr(album, "name", None):
        return str(album.name)
    return "Tidal"


def _apply_quality_sync(session: Any, tidalapi_mod: Any, quality_str: str) -> None:
    attr = _QUALITY_ATTR_MAP.get(quality_str.upper(), "high_lossless")
    quality_val = getattr(tidalapi_mod.Quality, attr, None)
    if quality_val is not None:
        session.audio_quality = quality_val


def _extract_stream_url_sync(session: Any, tidalapi_mod: Any, track: Any, quality_str: str) -> str | None:
    try:
        u = track.get_url()
        if isinstance(u, str) and u.startswith(("https://", "http://")):
            return u
    except Exception as exc:
        log.debug("tidal track.get_url() unavailable: %s", exc)

    def _try_manifest() -> str | None:
        stream = track.get_stream()
        manifest = stream.get_stream_manifest()
        if getattr(manifest, "is_encrypted", False):
            return None
        urls = manifest.get_urls() if hasattr(manifest, "get_urls") else getattr(manifest, "urls", None)
        if (
            isinstance(urls, list)
            and len(urls) == 1
            and isinstance(urls[0], str)
            and urls[0].startswith(("https://", "http://"))
        ):
            return urls[0]
        return None

    try:
        found = _try_manifest()
        if found:
            return found
    except Exception as exc:
        log.debug("tidal manifest extraction failed: %s", exc)

    if quality_str.upper() in ("HI_RES_LOSSLESS", "HI_RES"):
        prev_quality = getattr(session, "audio_quality", None)
        fallback_q = getattr(tidalapi_mod.Quality, "high_lossless", None)
        if fallback_q is not None and prev_quality != fallback_q:
            try:
                session.audio_quality = fallback_q
                return _try_manifest()
            except Exception as exc:
                log.debug("tidal LOSSLESS fallback extraction failed: %s", exc)
            finally:
                if prev_quality is not None:
                    session.audio_quality = prev_quality
    return None


@dataclass
class _PendingLogin:
    verification_uri_complete: str
    user_code: str
    expires_at: float
    task: asyncio.Task[None] | None = None


class TidalBridge:
    """Dual-mode Tidal HiFi resolver supporting native `tidalapi` and external `:8081` sidecar."""

    def __init__(
        self,
        data_dir: Path,
        get_music_settings: Callable[[], MusicSettings],
        *,
        tidal_token: str = "",
        on_activity: Callable[[str], None] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).resolve()
        self._get_music_settings = get_music_settings
        self._tidal_token = tidal_token.strip()
        self._on_activity = on_activity
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=8.0, follow_redirects=False)
        env_session_file = os.environ.get("TIDAL_SESSION_FILE", "").strip()
        self.session_file = (
            Path(env_session_file).expanduser().resolve()
            if env_session_file
            else (self._data_dir / ".tidal-session.json")
        )
        self._lock = threading.Lock()
        self._session: Any = None
        self._pending_login: _PendingLogin | None = None
        self._stream_cache: dict[str, tuple[str, float]] = {}

    def effective_bridge_url(self) -> str:
        cfg_url = _validate_bridge_url(self._get_music_settings().tidal_bridge_url)
        if cfg_url:
            return cfg_url
        for env_key in ("TIDAL_BRIDGE_URL", "STREAM_BRIDGE_URL"):
            val = _validate_bridge_url(os.environ.get(env_key, ""))
            if val:
                return val
        return ""

    def _quality(self) -> str:
        q = str(self._get_music_settings().tidal_quality or "LOSSLESS").upper()
        return q if q in _QUALITY_ATTR_MAP else "LOSSLESS"

    def _load_tidalapi(self) -> Any | None:
        try:
            import tidalapi  # type: ignore[import-untyped]

            return tidalapi
        except ImportError:
            log.warning("tidalapi package is not installed (install optional extra 'streams')")
            return None

    def _save_session_sync(self, session: Any) -> None:
        try:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            exp = getattr(session, "expiry_time", None)
            payload = {
                "token_type": getattr(session, "token_type", None) or "Bearer",
                "access_token": getattr(session, "access_token", None),
                "refresh_token": getattr(session, "refresh_token", None),
                "expiry_time": exp.isoformat() if isinstance(exp, dt.datetime) else (str(exp) if exp else None),
                "is_pkce": bool(getattr(session, "is_pkce", False)),
            }
            tmp = self.session_file.with_name(f"{self.session_file.name}.tmp.{os.getpid()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                if os.name == "posix":
                    os.chmod(tmp, 0o600)
                os.replace(tmp, self.session_file)
            except Exception:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except Exception as exc:
            log.warning("Failed to save Tidal session file: %s", exc)

    def _load_session_file_sync(self, session: Any) -> bool:
        if not self.session_file.is_file():
            return False
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            token_type = _extract_field(data.get("token_type")) or "Bearer"
            access_token = _extract_field(data.get("access_token"))
            refresh_token = _extract_field(data.get("refresh_token"))
            raw_exp = _extract_field(data.get("expiry_time"))
            is_pkce = bool(_extract_field(data.get("is_pkce")) or False)
            if not access_token:
                return False
            expiry_time: dt.datetime | None = None
            if isinstance(raw_exp, str) and raw_exp.strip():
                try:
                    expiry_time = dt.datetime.fromisoformat(raw_exp.strip())
                except ValueError:
                    expiry_time = None
            ok = bool(
                session.load_oauth_session(
                    str(token_type),
                    str(access_token),
                    str(refresh_token) if refresh_token else None,
                    expiry_time,
                    is_pkce=is_pkce,
                )
            )
            if ok:
                self._save_session_sync(session)
            return ok
        except Exception as exc:
            log.warning("Failed to load Tidal session file: %s", exc)
            return False

    def _check_session_logged_in_sync(self, session: Any) -> bool:
        if session is None:
            return False
        try:
            return bool(session.check_login())
        except Exception:
            return False

    def _ensure_session_sync(self) -> tuple[Any, Any] | tuple[None, None]:
        tidalapi_mod = self._load_tidalapi()
        if tidalapi_mod is None:
            return None, None
        with self._lock:
            if self._session is not None and self._check_session_logged_in_sync(self._session):
                _apply_quality_sync(self._session, tidalapi_mod, self._quality())
                return self._session, tidalapi_mod
            session = tidalapi_mod.Session()
            _apply_quality_sync(session, tidalapi_mod, self._quality())
            if self._load_session_file_sync(session):
                self._session = session
                return session, tidalapi_mod
            if self._tidal_token:
                try:
                    if session.load_oauth_session("Bearer", self._tidal_token, None, None):
                        self._session = session
                        return session, tidalapi_mod
                except Exception as exc:
                    log.warning("TIDAL_TOKEN load_oauth_session failed: %s", exc)
            self._session = None
            return None, None

    def _native_is_logged_in_sync(self) -> bool:
        session, _ = self._ensure_session_sync()
        return session is not None

    def _cache_stream_url(self, tid: str, stream_url: str) -> None:
        self._stream_cache[str(tid)] = (stream_url, time.monotonic() + _STREAM_CACHE_TTL_SEC)

    def _get_cached_stream_url(self, tid: str) -> str | None:
        entry = self._stream_cache.get(str(tid))
        if not entry:
            return None
        url, expires = entry
        if time.monotonic() < expires:
            return url
        self._stream_cache.pop(str(tid), None)
        return None

    async def _validate_stream_url(self, stream_url: str) -> bool:
        from moneypenny.music import is_safe_public_url_async

        cfg = self._get_music_settings()
        return await is_safe_public_url_async(
            stream_url,
            allow_lan=cfg.allow_lan_streams,
            allowed_hosts=cfg.allowed_stream_hosts,
        )

    async def external_health(self) -> dict[str, Any]:
        base = self.effective_bridge_url()
        if not base:
            return {"configured": False, "reachable": False, "logged_in": False, "url": ""}
        try:
            res = await self._http.get(f"{base}/health", timeout=3.0)
            if res.status_code == 200:
                data = res.json()
                return {
                    "configured": True,
                    "reachable": True,
                    "logged_in": bool(data.get("loggedIn")),
                    "url": base,
                }
        except Exception as exc:
            log.debug("External tidal-bridge health probe failed (%s): %s", base, exc)
        return {"configured": True, "reachable": False, "logged_in": False, "url": base}

    async def _resolve_track_external(self, uri: str, *, requested_by: str = "") -> tuple[Track, str] | None:
        from moneypenny.music import Track

        base = self.effective_bridge_url()
        if not base:
            return None
        try:
            res = await self._http.get(f"{base}/resolve", params={"uri": uri}, timeout=8.0)
            if res.status_code != 200:
                log.debug("External tidal-bridge /resolve returned %s", res.status_code)
                return None
            data = res.json()
        except Exception as exc:
            log.warning("External tidal-bridge /resolve failed: %s", exc)
            return None
        stream_url = str(data.get("streamUrl") or "").strip()
        if not stream_url or not await self._validate_stream_url(stream_url):
            return None
        parsed = parse_tidal_ref(uri)
        tid = parsed[1] if parsed and parsed[0] == "track" else str(data.get("id") or uri).strip()
        canonical_source = f"https://tidal.com/browse/track/{tid}" if tid.isdigit() else uri
        track = Track(
            track_key=f"tidal:{tid}",
            platform="tidal",
            source=canonical_source,
            title=str(data.get("title") or f"Tidal {tid}"),
            artist=str(data.get("artist") or "Tidal"),
            album=str(data.get("album") or "Tidal"),
            duration_sec=float(data.get("durationSec") or 0.0),
            requested_by=requested_by,
        )
        return track, stream_url

    async def _resolve_playlist_external(
        self,
        uri: str,
        *,
        requested_by: str = "",
        limit: int = 50,
    ) -> list[Track]:
        from moneypenny.music import Track

        base = self.effective_bridge_url()
        if not base:
            return []
        try:
            res = await self._http.get(f"{base}/playlist", params={"uri": uri}, timeout=10.0)
            if res.status_code != 200:
                return []
            data = res.json()
        except Exception as exc:
            log.warning("External tidal-bridge /playlist failed: %s", exc)
            return []
        rows = data.get("tracks") or []
        out: list[Track] = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            row_uri = str(row.get("uri") or "").strip()
            parsed = parse_tidal_ref(row_uri)
            tid = str(row.get("id") or (parsed[1] if parsed else "")).strip()
            if not tid:
                continue
            canonical_source = row_uri or f"https://tidal.com/browse/track/{tid}"
            out.append(
                Track(
                    track_key=f"tidal:{tid}",
                    platform="tidal",
                    source=canonical_source,
                    title=str(row.get("title") or f"Tidal {tid}"),
                    artist=str(row.get("artist") or "Tidal"),
                    album=str(row.get("album") or "Tidal"),
                    duration_sec=float(row.get("durationSec") or 0.0),
                    requested_by=requested_by,
                )
            )
        return out

    def _resolve_track_native_sync(self, tid: int) -> tuple[str | None, str, str, str, float] | None:
        session, tidalapi_mod = self._ensure_session_sync()
        if session is None or tidalapi_mod is None:
            return None
        quality = self._quality()
        track_obj = session.track(tid)
        if track_obj is None:
            return None
        stream_url = _extract_stream_url_sync(session, tidalapi_mod, track_obj, quality)
        name = str(getattr(track_obj, "name", "") or f"Tidal {tid}")
        artist = _track_artist_name(track_obj)
        album = _track_album_name(track_obj)
        dur = float(getattr(track_obj, "duration", 0.0) or 0.0)
        return stream_url, name, artist, album, dur

    def _resolve_collection_native_sync(
        self,
        kind: Literal["album", "playlist"],
        cid: str,
        limit: int,
    ) -> list[tuple[str, str, str, str, float]]:
        session, _ = self._ensure_session_sync()
        if session is None:
            return []
        obj = session.playlist(cid) if kind == "playlist" else session.album(cid)
        if obj is None:
            return []
        try:
            tracks = obj.tracks(limit=limit) if callable(getattr(obj, "tracks", None)) else list(obj.tracks)
        except Exception:
            tracks = getattr(obj, "items", lambda: [])()
        rows: list[tuple[str, str, str, str, float]] = []
        for t in (tracks or [])[:limit]:
            tid = getattr(t, "id", None)
            if tid is None:
                continue
            rows.append(
                (
                    str(tid),
                    str(getattr(t, "name", "") or f"Tidal {tid}"),
                    _track_artist_name(t),
                    _track_album_name(t),
                    float(getattr(t, "duration", 0.0) or 0.0),
                )
            )
        return rows

    def _search_tracks_native_sync(self, query: str, limit: int) -> list[tuple[str, str, str, str, float]]:
        session, tidalapi_mod = self._ensure_session_sync()
        if session is None or tidalapi_mod is None:
            return []
        res = session.search(query, models=[tidalapi_mod.Track], limit=limit)
        tracks = (res or {}).get("tracks") or []
        out: list[tuple[str, str, str, str, float]] = []
        for t in tracks[:limit]:
            tid = getattr(t, "id", None)
            if tid is None:
                continue
            out.append(
                (
                    str(tid),
                    str(getattr(t, "name", "") or f"Tidal {tid}"),
                    _track_artist_name(t),
                    _track_album_name(t),
                    float(getattr(t, "duration", 0.0) or 0.0),
                )
            )
        return out

    async def _scrape_public_tidal_title(self, tid: str) -> str | None:
        for page_url in (f"https://embed.tidal.com/tracks/{tid}", f"https://tidal.com/browse/track/{tid}"):
            try:
                res = await self._http.get(page_url, timeout=5.0)
                if res.status_code != 200:
                    continue
                body = res.text[:65536]
                for pattern in (_OG_TITLE_RE, _OG_TITLE_ALT_RE, _HTML_TITLE_RE):
                    if m := pattern.search(body):
                        cleaned = _clean_tidal_page_title(m.group(1))
                        if cleaned and cleaned.lower() != "tidal":
                            return cleaned
            except Exception as exc:
                log.debug("Tidal metadata scrape failed for %s: %s", page_url, exc)
        return None

    async def resolve_track(
        self,
        ref: str,
        *,
        requested_by: str = "",
        allow_youtube_fallback: bool = True,
    ) -> Track | None:
        from moneypenny.music import Track, resolve_youtube

        raw = _unwrap_ref(ref)
        parsed = parse_tidal_ref(raw)
        if parsed is not None:
            kind, tid = parsed
            if kind != "track":
                return None
        elif raw.isdigit():
            tid = raw
        else:
            return None

        canonical_uri = f"https://tidal.com/browse/track/{tid}"
        ext_res = await self._resolve_track_external(canonical_uri, requested_by=requested_by)
        if ext_res is not None:
            track, stream_url = ext_res
            self._cache_stream_url(tid, stream_url)
            return track

        meta_title = ""
        meta_artist = ""
        try:
            native = await asyncio.to_thread(self._resolve_track_native_sync, int(tid))
        except Exception as exc:
            log.warning("Native Tidal resolve failed for track %s: %s", tid, exc)
            native = None

        if native is not None:
            stream_url, name, artist, album, dur = native
            meta_title, meta_artist = name, artist
            if stream_url and await self._validate_stream_url(stream_url):
                self._cache_stream_url(tid, stream_url)
                return Track(
                    track_key=f"tidal:{tid}",
                    platform="tidal",
                    source=canonical_uri,
                    title=name,
                    artist=artist,
                    album=album,
                    duration_sec=dur,
                    requested_by=requested_by,
                )

        if not allow_youtube_fallback:
            return None

        search_q = f"{meta_artist} - {meta_title}".strip(" -") if meta_title else ""
        if not search_q:
            search_q = await self._scrape_public_tidal_title(tid) or ""
        if search_q:
            return await resolve_youtube(search_q, requested_by=requested_by)
        return None

    async def resolve_collection(
        self,
        ref: str,
        *,
        requested_by: str = "",
        limit: int = 50,
    ) -> list[Track]:
        from moneypenny.music import Track

        raw = _unwrap_ref(ref)
        parsed = parse_tidal_ref(raw)
        if parsed is None or parsed[0] not in ("album", "playlist"):
            return []
        kind, cid = parsed
        cap = max(1, min(200, int(limit)))

        if kind == "playlist":
            ext_tracks = await self._resolve_playlist_external(raw, requested_by=requested_by, limit=cap)
            if ext_tracks:
                return ext_tracks

        try:
            rows = await asyncio.to_thread(self._resolve_collection_native_sync, kind, cid, cap)
        except Exception as exc:
            log.warning("Native Tidal %s resolve failed (%s): %s", kind, cid, exc)
            return []
        return [
            Track(
                track_key=f"tidal:{tid}",
                platform="tidal",
                source=f"https://tidal.com/browse/track/{tid}",
                title=title,
                artist=artist,
                album=album,
                duration_sec=dur,
                requested_by=requested_by,
            )
            for tid, title, artist, album, dur in rows
        ]

    async def search_tracks(self, query: str, *, requested_by: str = "", limit: int = 5) -> list[Track]:
        from moneypenny.music import Track

        q = query.strip()
        if not q:
            return []
        cap = max(1, min(25, int(limit)))
        try:
            rows = await asyncio.to_thread(self._search_tracks_native_sync, q, cap)
        except Exception as exc:
            log.warning("Native Tidal search failed for %r: %s", q, exc)
            return []
        return [
            Track(
                track_key=f"tidal:{tid}",
                platform="tidal",
                source=f"https://tidal.com/browse/track/{tid}",
                title=title,
                artist=artist,
                album=album,
                duration_sec=dur,
                requested_by=requested_by,
            )
            for tid, title, artist, album, dur in rows
        ]

    async def resolve_playback_url(self, track: Track) -> str | None:
        from moneypenny.music import resolve_youtube

        tid = ""
        if track.track_key.startswith("tidal:"):
            tid = track.track_key.split(":", 1)[1].strip()
        if not tid:
            parsed = parse_tidal_ref(track.source)
            if parsed and parsed[0] == "track":
                tid = parsed[1]

        if tid:
            cached = self._get_cached_stream_url(tid)
            if cached:
                return cached
            canonical_uri = f"https://tidal.com/browse/track/{tid}"
            ext_res = await self._resolve_track_external(canonical_uri, requested_by=track.requested_by)
            if ext_res is not None:
                _, stream_url = ext_res
                self._cache_stream_url(tid, stream_url)
                return stream_url
            try:
                native = await asyncio.to_thread(self._resolve_track_native_sync, int(tid))
            except Exception as exc:
                log.warning("Native Tidal playback re-resolve failed for %s: %s", tid, exc)
                native = None
            if native is not None and native[0] and await self._validate_stream_url(native[0]):
                self._cache_stream_url(tid, native[0])
                return native[0]

        if track.title:
            search_q = f"{track.artist} - {track.title}".strip(" -")
            yt = await resolve_youtube(search_q, requested_by=track.requested_by)
            if yt is not None:
                return yt.source
        return None

    async def start_device_login(self) -> dict[str, Any]:
        now = time.monotonic()
        pending = self._pending_login
        if pending is not None and pending.expires_at > now and pending.task is not None and not pending.task.done():
            return {
                "ok": True,
                "url": pending.verification_uri_complete,
                "user_code": pending.user_code,
                "expires_in_sec": int(pending.expires_at - now),
            }

        tidalapi_mod = self._load_tidalapi()
        if tidalapi_mod is None:
            return {"ok": False, "error": "tidalapi package is not installed."}

        def _init_login() -> tuple[Any, Any]:
            session = tidalapi_mod.Session()
            _apply_quality_sync(session, tidalapi_mod, self._quality())
            link_login = session.get_link_login()
            return session, link_login

        try:
            session, link_login = await asyncio.to_thread(_init_login)
        except Exception as exc:
            log.warning("Tidal device login init failed: %s", exc)
            return {"ok": False, "error": f"Failed to initiate Tidal device login: {exc}"}

        raw_uri = str(getattr(link_login, "verification_uri_complete", "") or "").strip()
        if raw_uri and not raw_uri.startswith(("https://", "http://")):
            raw_uri = f"https://{raw_uri}"
        user_code = str(getattr(link_login, "user_code", "") or "").strip()
        expires_in = int(float(getattr(link_login, "expires_in", 300) or 300))

        async def _poll() -> None:
            try:
                ok = await asyncio.to_thread(session.process_link_login, link_login, True)
                if ok:
                    with self._lock:
                        self._session = session
                    await asyncio.to_thread(self._save_session_sync, session)
                    if self._on_activity is not None:
                        self._on_activity("Tidal HiFi login complete - session saved.")
                else:
                    log.warning("Tidal device login did not complete.")
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.warning("Tidal device login polling failed: %s", exc)
            finally:
                if self._pending_login is not None and self._pending_login.user_code == user_code:
                    self._pending_login = None

        task = asyncio.create_task(_poll(), name="tidal-device-login")
        self._pending_login = _PendingLogin(
            verification_uri_complete=raw_uri,
            user_code=user_code,
            expires_at=time.monotonic() + max(30, expires_in),
            task=task,
        )
        return {
            "ok": True,
            "url": raw_uri,
            "user_code": user_code,
            "expires_in_sec": expires_in,
        }

    async def _cancel_pending_login(self) -> None:
        pending = self._pending_login
        self._pending_login = None
        if pending is not None and pending.task is not None:
            pending.task.cancel()
            try:
                await pending.task
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("Tidal pending login task ended with error: %s", exc)

    async def logout(self) -> None:
        await self._cancel_pending_login()
        with self._lock:
            self._session = None
        self._stream_cache.clear()
        try:
            if self.session_file.is_file():
                self.session_file.unlink()
        except OSError as exc:
            log.warning("Failed to delete Tidal session file: %s", exc)

    async def diagnostics(self) -> dict[str, Any]:
        ext = await self.external_health()
        native_ok = await asyncio.to_thread(self._native_is_logged_in_sync)
        pending = self._pending_login
        now = time.monotonic()
        pending_active = (
            pending is not None
            and pending.expires_at > now
            and pending.task is not None
            and not pending.task.done()
        )
        if ext["configured"] and ext["reachable"]:
            mode = "external"
        elif native_ok:
            mode = "native"
        elif ext["configured"]:
            mode = "external_unreachable"
        else:
            mode = "unauthenticated"
        return {
            "mode": mode,
            "logged_in": bool(ext["logged_in"] or native_ok),
            "quality": self._quality(),
            "bridge_url": ext["url"],
            "bridge_reachable": bool(ext["reachable"]),
            "bridge_logged_in": bool(ext["logged_in"]),
            "native_logged_in": bool(native_ok),
            "session_file_present": self.session_file.is_file(),
            "pending_login_url": pending.verification_uri_complete if pending_active and pending else "",
            "pending_user_code": pending.user_code if pending_active and pending else "",
            "pending_expires_in_sec": int(pending.expires_at - now) if pending_active and pending else 0,
        }

    async def close(self) -> None:
        await self._cancel_pending_login()
        if self._owns_http:
            await self._http.aclose()
