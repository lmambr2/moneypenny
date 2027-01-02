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
import datetime
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from moneypenny.config import MusicSettings

# music.Track is constructed inside _music(). A module-level import here cycles with music.py.
Track = Any

log = logging.getLogger(__name__)

TIDAL_HOSTS = {"tidal.com", "www.tidal.com", "listen.tidal.com", "embed.tidal.com"}
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.com", "www.spotify.com"}
_TIDAL_CDN_SUFFIXES = (".audio.tidal.com", ".resources.tidal.com")

_TS_BBCODE_URL_RE = re.compile(r"^\[url=(https?://[^\]\s]+)\](.*?)\[/url\]$", re.IGNORECASE | re.DOTALL)
_TS_BBCODE_SIMPLE_URL_RE = re.compile(r"^\[url\](https?://[^\[\]\s]+)\[/url\]$", re.IGNORECASE)
_ANGLE_URL_RE = re.compile(r"^<(https?://[^>\s]+)>$")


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


def _music():
    """Import music lazily so music.py can re-export this module without a cycle."""
    import moneypenny.music as music

    return music


_TIDAL_HOSTS = {"tidal.com", "www.tidal.com", "listen.tidal.com", "embed.tidal.com"}
_TIDAL_PATH_RE = re.compile(r"^/(?:browse/)?(track|album|playlist|mix)/([A-Za-z0-9-]+)")
_TIDAL_URI_RE = re.compile(r"^tidal:(track|album|playlist|mix):([A-Za-z0-9-]+)$", re.IGNORECASE)
_TIDAL_KEY_RE = re.compile(r"^(?:stream:)?tidal:(\d+)$", re.IGNORECASE)
_TIDAL_QUALITIES = ("LOW", "HIGH", "LOSSLESS", "HI_RES_LOSSLESS")

def parse_tidal_ref(raw: str) -> tuple[str, str] | None:
    """Parse a Tidal URL or `tidal:<kind>:<id>` URI into `(kind, id)`."""
    cleaned = raw.strip()
    m_uri = _TIDAL_URI_RE.match(cleaned)
    if m_uri:
        return m_uri.group(1).lower(), m_uri.group(2)
    host, path = _music()._url_host_and_path(cleaned)
    if host in _TIDAL_HOSTS:
        m_path = _TIDAL_PATH_RE.match(path)
        if m_path:
            return m_path.group(1).lower(), m_path.group(2)
    return None


def _extract_tidal_track_id(raw_or_key: str) -> int | None:
    cleaned = raw_or_key.strip()
    m_key = _TIDAL_KEY_RE.match(cleaned)
    if m_key:
        return int(m_key.group(1))
    ref = parse_tidal_ref(cleaned)
    if ref and ref[0] == "track" and ref[1].isdigit():
        return int(ref[1])
    return None


def _resolve_quality_enum(tidalapi_mod: Any, quality: str) -> Any:
    q_norm = quality.strip().upper()
    q_cls = tidalapi_mod.Quality
    mapping = {
        "LOW": q_cls.low_96k,
        "HIGH": q_cls.low_320k,
        "LOSSLESS": q_cls.high_lossless,
        "HI_RES_LOSSLESS": q_cls.hi_res_lossless,
    }
    return mapping.get(q_norm, q_cls.high_lossless)


def _parse_tidal_token_payload(raw_text: str) -> dict[str, Any] | None:
    """Parse flat JSON, tidalapi nested JSON, or a plain bearer token string."""
    cleaned = raw_text.strip()
    if not cleaned:
        return None
    if cleaned.startswith("{"):
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None

        def _val(key: str) -> Any:
            v = data.get(key)
            if isinstance(v, dict) and "data" in v:
                return v.get("data")
            return v

        access_token = str(_val("access_token") or "").strip()
        refresh_token = str(_val("refresh_token") or "").strip()
        token_type = str(_val("token_type") or "Bearer").strip() or "Bearer"
        expiry_raw = _val("expiry_time")
        expiry_time: datetime.datetime | str | None = None
        if isinstance(expiry_raw, str) and expiry_raw.strip():
            expiry_time = expiry_raw.strip()
        elif isinstance(expiry_raw, datetime.datetime):
            expiry_time = expiry_raw
        is_pkce = bool(_val("is_pkce")) if _val("is_pkce") is not None else False
        if not access_token and not refresh_token:
            return None
        return {
            "token_type": token_type,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expiry_time": expiry_time,
            "is_pkce": is_pkce,
        }
    return {
        "token_type": "Bearer",
        "access_token": cleaned,
        "refresh_token": "",
        "expiry_time": None,
        "is_pkce": False,
    }


def _media_track_to_track(item: Any, *, requested_by: str = "") -> Track | None:
    raw_id = getattr(item, "id", None)
    if raw_id is None:
        return None
    try:
        tid = int(raw_id)
    except (TypeError, ValueError):
        return None
    name = str(getattr(item, "name", "") or "").strip()
    if not name:
        return None
    artists_list = getattr(item, "artists", None)
    artist = ""
    if isinstance(artists_list, (list, tuple)) and artists_list:
        names = [str(getattr(a, "name", "") or "").strip() for a in artists_list]
        artist = ", ".join(n for n in names if n)
    if not artist:
        single_artist = getattr(item, "artist", None)
        artist = str(getattr(single_artist, "name", "") or "").strip()
    album_obj = getattr(item, "album", None)
    album = str(getattr(album_obj, "name", "") or "").strip()
    duration = float(getattr(item, "duration", 0.0) or 0.0)
    return _music().Track(
        track_key=f"tidal:{tid}",
        platform="tidal",
        source=f"https://tidal.com/browse/track/{tid}",
        title=name,
        artist=artist,
        album=album,
        duration_sec=duration,
        requested_by=requested_by,
    )


def _extract_playable_tidal_url(track_obj: Any) -> str | None:
    """Return a single-file playable CDN URL via `get_url()` or unencrypted BTS manifest fallback."""
    try:
        direct_url = track_obj.get_url()
        if direct_url:
            return str(direct_url)
    except Exception as exc:  # noqa: BLE001 - fall back to stream manifest inspection
        log.debug("Tidal get_url unavailable (%s); trying stream manifest", type(exc).__name__)
    try:
        stream = track_obj.get_stream()
        manifest = stream.get_stream_manifest()
        if getattr(manifest, "is_encrypted", False):
            return None
        urls = list(manifest.get_urls() or [])
        if len(urls) == 1 and urls[0]:
            return str(urls[0])
    except Exception as exc:  # noqa: BLE001 - caller may retry LOSSLESS or fallback
        log.debug("Tidal get_stream manifest unavailable (%s)", type(exc).__name__)
    return None


def _import_tidalapi() -> Any | None:
    try:
        import tidalapi  # type: ignore[import-untyped]
    except ImportError:
        return None
    return tidalapi


def _new_tidal_session(tidalapi_mod: Any, q_enum: Any) -> Any:
    cfg_cls = getattr(tidalapi_mod, "Config", None)
    sess = tidalapi_mod.Session(cfg_cls(quality=q_enum)) if cfg_cls is not None else tidalapi_mod.Session()
    _set_session_quality(sess, q_enum)
    return sess


def _get_session_quality(sess: Any) -> Any:
    cfg = getattr(sess, "config", None)
    if cfg is not None and hasattr(cfg, "quality"):
        return cfg.quality
    return getattr(sess, "audio_quality", None)


def _set_session_quality(sess: Any, q_enum: Any) -> None:
    cfg = getattr(sess, "config", None)
    if cfg is not None and hasattr(cfg, "quality"):
        cfg.quality = q_enum
    elif hasattr(sess, "audio_quality"):
        sess.audio_quality = q_enum


class TidalSessionManager:
    """Thread-safe dual-mode Tidal HiFi manager (native `tidalapi` + optional external `:8081` bridge)."""

    def __init__(
        self,
        session_file: Path | None = None,
        *,
        get_music_settings: Callable[[], MusicSettings] | None = None,
    ) -> None:
        self.session_file = session_file
        self._get_music_settings = get_music_settings
        self._lock = threading.RLock()
        self._session: Any | None = None
        self._pending_login: dict[str, Any] | None = None
        self._ext_stream_cache: dict[int, tuple[str, float]] = {}

    def effective_bridge_url(self) -> str:
        """Return configured external `:8081` bridge URL (settings -> TIDAL_BRIDGE_URL -> STREAM_BRIDGE_URL)."""
        if self._get_music_settings is not None:
            try:
                cfg_url = str(self._get_music_settings().tidal_bridge_url or "").strip()
                if cfg_url:
                    return cfg_url.rstrip("/")
            except Exception:  # noqa: BLE001
                log.debug("Failed reading music.tidal_bridge_url")
        for env_key in ("TIDAL_BRIDGE_URL", "STREAM_BRIDGE_URL"):
            env_val = str(os.environ.get(env_key) or "").strip()
            if env_val:
                return env_val.rstrip("/")
        return ""

    async def _ext_health(self) -> dict[str, Any]:
        base = self.effective_bridge_url()
        if not base:
            return {"configured": False, "url": "", "reachable": False, "logged_in": False}
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                res = await client.get(f"{base}/health")
                if res.status_code == 200:
                    data = res.json() if res.content else {}
                    logged = bool(
                        data.get("logged_in")
                        or data.get("tidal_logged_in")
                        or data.get("authenticated")
                        or data.get("ok")
                    )
                    return {"configured": True, "url": base, "reachable": True, "logged_in": logged}
        except Exception as exc:  # noqa: BLE001
            log.debug("External Tidal bridge /health failed (%s)", type(exc).__name__)
        return {"configured": True, "url": base, "reachable": False, "logged_in": False}

    async def _ext_resolve(self, uri: str) -> dict[str, Any] | None:
        base = self.effective_bridge_url()
        if not base:
            return None
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.get(f"{base}/resolve", params={"uri": uri})
                if res.status_code != 200:
                    return None
                data = res.json()
                return data if isinstance(data, dict) else None
        except Exception as exc:  # noqa: BLE001
            log.debug("External Tidal bridge /resolve failed (%s)", type(exc).__name__)
            return None

    async def _ext_playlist(self, uri: str) -> list[dict[str, Any]] | None:
        base = self.effective_bridge_url()
        if not base:
            return None
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(f"{base}/playlist", params={"uri": uri})
                if res.status_code != 200:
                    return None
                data = res.json()
                items = data.get("tracks") if isinstance(data, dict) else data
                return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else None
        except Exception as exc:  # noqa: BLE001
            log.debug("External Tidal bridge /playlist failed (%s)", type(exc).__name__)
            return None

    async def close(self) -> None:
        """Clear cached ephemeral stream URLs on shutdown."""
        self._ext_stream_cache.clear()

    def _safe_session_path(self) -> Path | None:
        if self.session_file is None:
            return None
        parent = self.session_file.parent.resolve()
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            os.chmod(parent, 0o700)
        target = self.session_file.resolve()
        if os.path.commonpath([str(parent), str(target)]) != str(parent) or target.parent != parent:
            raise ValueError("Invalid Tidal session file path")
        return target

    def _save_session_locked(self, sess: Any) -> None:
        target = self._safe_session_path()
        if target is None:
            return
        expiry = getattr(sess, "expiry_time", None)
        if isinstance(expiry, datetime.datetime):
            expiry_iso: str | None = expiry.isoformat()
        elif isinstance(expiry, str) and expiry.strip():
            expiry_iso = expiry.strip()
        else:
            expiry_iso = None
        payload = {
            "token_type": {"data": str(getattr(sess, "token_type", "Bearer") or "Bearer")},
            "session_id": {"data": getattr(sess, "session_id", None)},
            "access_token": {"data": str(getattr(sess, "access_token", "") or "")},
            "refresh_token": {"data": getattr(sess, "refresh_token", None)},
            "is_pkce": {"data": bool(getattr(sess, "is_pkce", False))},
            "expiry_time": {"data": expiry_iso},
        }
        tmp = target.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, target)
            if os.name == "posix":
                os.chmod(target, 0o600)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def _sync_rotated_tokens_locked(self, sess: Any, prev_pair: tuple[str, str]) -> None:
        cur_pair = (
            str(getattr(sess, "access_token", "") or ""),
            str(getattr(sess, "refresh_token", "") or ""),
        )
        if cur_pair == prev_pair or self.session_file is None:
            return
        if self.session_file.is_file() or prev_pair[1]:
            try:
                self._save_session_locked(sess)
            except Exception as exc:  # noqa: BLE001 - avoid crashing playback on persist error
                log.warning("Failed to persist rotated Tidal session (%s)", type(exc).__name__)

    def _ensure_session_sync(
        self,
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
    ) -> Any | None:
        tidalapi = _import_tidalapi()
        if tidalapi is None:
            return None

        q_enum = _resolve_quality_enum(tidalapi, quality)
        with self._lock:
            if self._session is not None and getattr(self._session, "access_token", None):
                _set_session_quality(self._session, q_enum)
                return self._session

            payload: dict[str, Any] | None = None
            from_file = False
            if self.session_file is not None and self.session_file.is_file():
                try:
                    payload = _parse_tidal_token_payload(self.session_file.read_text(encoding="utf-8"))
                    from_file = payload is not None
                except OSError as exc:
                    log.debug("Failed reading Tidal session file (%s)", type(exc).__name__)

            if payload is None:
                if tidal_token.strip():
                    payload = _parse_tidal_token_payload(tidal_token)
                    if payload is not None and tidal_refresh_token.strip() and not payload["refresh_token"]:
                        payload["refresh_token"] = tidal_refresh_token.strip()
                elif tidal_refresh_token.strip():
                    payload = {
                        "token_type": "Bearer",
                        "access_token": "",
                        "refresh_token": tidal_refresh_token.strip(),
                        "expiry_time": None,
                        "is_pkce": False,
                    }

            if payload is None:
                return None

            sess = _new_tidal_session(tidalapi, q_enum)
            token_type = str(payload.get("token_type") or "Bearer")
            access_token = str(payload.get("access_token") or "")
            refresh_token = str(payload.get("refresh_token") or "")
            expiry_time = payload.get("expiry_time")
            is_pkce = bool(payload.get("is_pkce"))
            prev_pair = (access_token, refresh_token)

            try:
                if not access_token and refresh_token:
                    sess.token_refresh(refresh_token)
                    access_token = str(getattr(sess, "access_token", "") or "")
                    refresh_token = str(getattr(sess, "refresh_token", "") or refresh_token)
                    expiry_time = getattr(sess, "expiry_time", expiry_time)
                    token_type = str(getattr(sess, "token_type", token_type) or token_type)
                if not access_token:
                    return None
                ok = sess.load_oauth_session(
                    token_type,
                    access_token,
                    refresh_token or None,
                    expiry_time,
                    is_pkce,
                )
            except Exception as exc:  # noqa: BLE001 - never log token contents
                log.warning("Tidal OAuth session load failed (%s)", type(exc).__name__)
                return None

            if not ok:
                return None

            self._session = sess
            rotated = (
                str(getattr(sess, "access_token", "") or ""),
                str(getattr(sess, "refresh_token", "") or ""),
            ) != prev_pair
            if self.session_file is not None and (from_file or rotated):
                try:
                    self._save_session_locked(sess)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Failed to save Tidal session file (%s)", type(exc).__name__)
            return sess

    def _start_login_sync(self, quality: str = "LOSSLESS") -> tuple[dict[str, Any], Any]:
        import concurrent.futures

        tidalapi = _import_tidalapi()
        if tidalapi is None:
            raise RuntimeError("tidalapi is not installed")

        q_enum = _resolve_quality_enum(tidalapi, quality)
        sess = _new_tidal_session(tidalapi, q_enum)
        if hasattr(sess, "login_oauth"):
            login_info, future = sess.login_oauth()
        else:
            login_info = sess.get_link_login()
            future = concurrent.futures.Future()

            def _poll_link() -> None:
                try:
                    ok = bool(sess.process_link_login(login_info, True))
                    future.set_result(ok)
                except Exception as exc:  # noqa: BLE001
                    future.set_exception(exc)

            threading.Thread(target=_poll_link, daemon=True, name="tidal-link-login").start()
        raw_url = str(
            getattr(login_info, "verification_uri_complete", "")
            or getattr(login_info, "verification_uri", "")
            or ""
        ).strip()
        if raw_url and not raw_url.startswith(("http://", "https://")):
            raw_url = f"https://{raw_url}"
        user_code = str(getattr(login_info, "user_code", "") or "").strip()
        expires_in = int(float(getattr(login_info, "expires_in", 300) or 300))

        def _on_done(fut: Any) -> None:
            with self._lock:
                self._pending_login = None
                try:
                    if fut.exception() is not None:
                        return
                    if not sess.check_login():
                        return
                    self._session = sess
                    self._save_session_locked(sess)
                except Exception as exc:  # noqa: BLE001 - never leak auth exceptions/tokens
                    log.warning("Tidal device login completion failed (%s)", type(exc).__name__)

        future.add_done_callback(_on_done)
        public_info = {
            "verification_url": raw_url,
            "user_code": user_code,
            "expires_in": expires_in,
        }
        with self._lock:
            self._pending_login = dict(public_info)
        return public_info, future

    async def start_device_login(self, *, quality: str = "LOSSLESS") -> dict[str, Any]:
        """Start non-blocking Tidal OAuth device-code login and return public link details only."""
        public_info, _future = await asyncio.to_thread(self._start_login_sync, quality)
        return public_info

    async def run_device_login_blocking(
        self,
        *,
        quality: str = "LOSSLESS",
        timeout: float = 300.0,
    ) -> tuple[dict[str, Any], bool]:
        """Start device-code login and wait for approval (CLI helper)."""
        public_info, future = await asyncio.to_thread(self._start_login_sync, quality)
        ok = False
        try:
            await asyncio.to_thread(future.result, max(1.0, float(timeout)))
            with self._lock:
                ok = self._session is not None
        except Exception as exc:  # noqa: BLE001
            log.warning("Tidal blocking login failed (%s)", type(exc).__name__)
        return public_info, ok

    def status(
        self,
        *,
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
    ) -> dict[str, Any]:
        """Return safe non-secret Tidal session diagnostics."""
        bridge_url = self.effective_bridge_url()
        with self._lock:
            sess = self._session
            pending = dict(self._pending_login) if self._pending_login else None
            session_file_present = bool(self.session_file is not None and self.session_file.is_file())
            logged_in = bool(sess is not None and getattr(sess, "access_token", None))
            country = str(getattr(sess, "country_code", "") or "") if sess is not None else ""
        return {
            "mode": "external" if bridge_url else "native",
            "logged_in": logged_in,
            "native_logged_in": logged_in,
            "configured": bool(
                bridge_url or session_file_present or tidal_token.strip() or tidal_refresh_token.strip()
            ),
            "bridge_url": bridge_url,
            "session_file_present": session_file_present,
            "quality": quality.strip().upper() if quality.strip().upper() in _TIDAL_QUALITIES else "LOSSLESS",
            "country_code": country,
            "pending_login_url": pending.get("verification_url", "") if pending else "",
            "pending_user_code": pending.get("user_code", "") if pending else "",
        }

    async def check_status_live(
        self,
        *,
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
    ) -> dict[str, Any]:
        ext = await self._ext_health()
        st = self.status(
            tidal_token=tidal_token,
            tidal_refresh_token=tidal_refresh_token,
            quality=quality,
        )
        if st["configured"] and not st["native_logged_in"]:
            has_local_creds = (
                (self.session_file is not None and self.session_file.is_file())
                or bool(tidal_token.strip())
                or bool(tidal_refresh_token.strip())
            )
            if has_local_creds:
                await asyncio.to_thread(
                    self._ensure_session_sync,
                    tidal_token,
                    tidal_refresh_token,
                    quality,
                )
                st = self.status(
                    tidal_token=tidal_token,
                    tidal_refresh_token=tidal_refresh_token,
                    quality=quality,
                )
        st["bridge_reachable"] = bool(ext["reachable"])
        st["bridge_logged_in"] = bool(ext["logged_in"])
        if ext["configured"] and ext["reachable"]:
            st["mode"] = "external"
            st["logged_in"] = bool(ext["logged_in"] or st["native_logged_in"])
        elif st["native_logged_in"]:
            st["mode"] = "native"
        elif ext["configured"]:
            st["mode"] = "external_unreachable"
        else:
            st["mode"] = "native"
        return st

    def logout(self) -> bool:
        self._ext_stream_cache.clear()
        with self._lock:
            self._session = None
            self._pending_login = None
            if self.session_file is not None:
                try:
                    self.session_file.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("Failed to remove Tidal session file (%s)", type(exc).__name__)
        return True

    def _resolve_track_sync(
        self,
        track_id: int,
        requested_by: str,
        tidal_token: str,
        tidal_refresh_token: str,
        quality: str,
    ) -> Track | None:
        sess = self._ensure_session_sync(tidal_token, tidal_refresh_token, quality)
        if sess is None:
            return None
        with self._lock:
            prev_pair = (
                str(getattr(sess, "access_token", "") or ""),
                str(getattr(sess, "refresh_token", "") or ""),
            )
            try:
                item = sess.track(track_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("Tidal track lookup failed (%s)", type(exc).__name__)
                return None
            self._sync_rotated_tokens_locked(sess, prev_pair)
        return _media_track_to_track(item, requested_by=requested_by)

    async def resolve_track(
        self,
        track_id: int,
        *,
        requested_by: str = "",
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
    ) -> Track | None:
        if self.effective_bridge_url():
            canonical_uri = f"https://tidal.com/browse/track/{track_id}"
            data = await self._ext_resolve(canonical_uri)
            if data:
                stream_url = str(data.get("stream_url") or data.get("url") or "").strip()
                if stream_url and await _music().is_safe_public_url_async(stream_url):
                    self._ext_stream_cache[track_id] = (stream_url, time.monotonic() + 240.0)
                return _music().Track(
                    track_key=f"tidal:{track_id}",
                    platform="tidal",
                    source=canonical_uri,
                    title=str(data.get("title") or data.get("name") or f"Tidal {track_id}").strip(),
                    artist=str(data.get("artist") or "").strip(),
                    album=str(data.get("album") or "").strip(),
                    duration_sec=float(data.get("duration") or data.get("duration_sec") or 0.0),
                    requested_by=requested_by,
                )
        return await asyncio.to_thread(
            self._resolve_track_sync,
            track_id,
            requested_by,
            tidal_token,
            tidal_refresh_token,
            quality,
        )

    def _resolve_stream_url_sync(
        self,
        track_id: int,
        tidal_token: str,
        tidal_refresh_token: str,
        quality: str,
    ) -> str | None:
        tidalapi = _import_tidalapi()
        if tidalapi is None:
            return None

        sess = self._ensure_session_sync(tidal_token, tidal_refresh_token, quality)
        if sess is None:
            return None
        q_norm = quality.strip().upper()
        with self._lock:
            prev_pair = (
                str(getattr(sess, "access_token", "") or ""),
                str(getattr(sess, "refresh_token", "") or ""),
            )
            orig_quality = _get_session_quality(sess)
            try:
                track_obj = sess.track(track_id)
                url = _extract_playable_tidal_url(track_obj)
                if not url and q_norm == "HI_RES_LOSSLESS":
                    # Multi-segment MPEG-DASH cannot play via a single init URL; step down to single-file FLAC.
                    _set_session_quality(sess, tidalapi.Quality.high_lossless)
                    fallback_obj = sess.track(track_id)
                    url = _extract_playable_tidal_url(fallback_obj)
            except Exception as exc:  # noqa: BLE001
                log.warning("Tidal stream URL resolve failed (%s)", type(exc).__name__)
                return None
            finally:
                if orig_quality is not None:
                    _set_session_quality(sess, orig_quality)
            self._sync_rotated_tokens_locked(sess, prev_pair)
        return url

    async def resolve_stream_url(
        self,
        track_id: int,
        *,
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
    ) -> str | None:
        if self.effective_bridge_url():
            cached = self._ext_stream_cache.get(track_id)
            if cached and cached[1] > time.monotonic():
                if await _music().is_safe_public_url_async(cached[0]):
                    return cached[0]
                self._ext_stream_cache.pop(track_id, None)
            data = await self._ext_resolve(f"https://tidal.com/browse/track/{track_id}")
            if data:
                stream_url = str(data.get("stream_url") or data.get("url") or "").strip()
                if stream_url and await _music().is_safe_public_url_async(stream_url):
                    self._ext_stream_cache[track_id] = (stream_url, time.monotonic() + 240.0)
                    return stream_url
        url = await asyncio.to_thread(
            self._resolve_stream_url_sync,
            track_id,
            tidal_token,
            tidal_refresh_token,
            quality,
        )
        if not url:
            return None
        if not await _music().is_safe_public_url_async(url):
            log.warning("Rejected unsafe Tidal stream URL host")
            return None
        return url

    def _resolve_collection_sync(
        self,
        kind: str,
        collection_id: str,
        requested_by: str,
        tidal_token: str,
        tidal_refresh_token: str,
        quality: str,
        limit: int,
    ) -> list[Track]:
        sess = self._ensure_session_sync(tidal_token, tidal_refresh_token, quality)
        if sess is None:
            return []
        cap = max(1, min(50, int(limit)))
        with self._lock:
            prev_pair = (
                str(getattr(sess, "access_token", "") or ""),
                str(getattr(sess, "refresh_token", "") or ""),
            )
            try:
                if kind == "album":
                    raw_items = list(sess.album(collection_id).tracks(limit=cap))
                elif kind == "playlist":
                    raw_items = list(sess.playlist(collection_id).tracks(limit=cap))
                elif kind == "mix":
                    raw_items = list(sess.mix(collection_id).items())
                else:
                    return []
            except Exception as exc:  # noqa: BLE001
                log.warning("Tidal %s resolve failed (%s)", kind, type(exc).__name__)
                return []
            self._sync_rotated_tokens_locked(sess, prev_pair)
        out: list[Track] = []
        for item in raw_items:
            tr = _media_track_to_track(item, requested_by=requested_by)
            if tr is not None:
                out.append(tr)
                if len(out) >= cap:
                    break
        return out

    async def resolve_collection(
        self,
        kind: str,
        collection_id: str,
        *,
        requested_by: str = "",
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
        limit: int = 25,
    ) -> list[Track]:
        if self.effective_bridge_url() and kind in ("album", "playlist"):
            uri = f"https://tidal.com/browse/{kind}/{collection_id}"
            items = await self._ext_playlist(uri)
            if items:
                cap = max(1, min(50, int(limit)))
                out: list[Track] = []
                for row in items:
                    row_uri = str(row.get("uri") or row.get("url") or "").strip()
                    tid = _extract_tidal_track_id(row_uri) or _extract_tidal_track_id(str(row.get("id") or ""))
                    if tid is None and str(row.get("id") or "").isdigit():
                        tid = int(str(row.get("id")))
                    if tid is None:
                        continue
                    out.append(
                        _music().Track(
                            track_key=f"tidal:{tid}",
                            platform="tidal",
                            source=f"https://tidal.com/browse/track/{tid}",
                            title=str(row.get("title") or row.get("name") or f"Tidal {tid}").strip(),
                            artist=str(row.get("artist") or "").strip(),
                            album=str(row.get("album") or "").strip(),
                            duration_sec=float(row.get("duration") or row.get("duration_sec") or 0.0),
                            requested_by=requested_by,
                        )
                    )
                    if len(out) >= cap:
                        break
                if out:
                    return out
        return await asyncio.to_thread(
            self._resolve_collection_sync,
            kind,
            collection_id,
            requested_by,
            tidal_token,
            tidal_refresh_token,
            quality,
            limit,
        )

    def _search_tracks_sync(
        self,
        query: str,
        requested_by: str,
        tidal_token: str,
        tidal_refresh_token: str,
        quality: str,
        limit: int,
    ) -> list[Track]:
        tidalapi = _import_tidalapi()
        if tidalapi is None:
            return []

        clean_q = query.strip()
        if not clean_q:
            return []
        sess = self._ensure_session_sync(tidal_token, tidal_refresh_token, quality)
        if sess is None:
            return []
        cap = max(1, min(25, int(limit)))
        media_mod = getattr(tidalapi, "media", None)
        track_model = getattr(media_mod, "Track", None) if media_mod is not None else getattr(tidalapi, "Track", None)
        models = [track_model] if track_model is not None else None
        with self._lock:
            prev_pair = (
                str(getattr(sess, "access_token", "") or ""),
                str(getattr(sess, "refresh_token", "") or ""),
            )
            try:
                res = sess.search(clean_q, models=models, limit=cap)
            except Exception as exc:  # noqa: BLE001
                log.warning("Tidal search failed (%s)", type(exc).__name__)
                return []
            self._sync_rotated_tokens_locked(sess, prev_pair)
        raw_tracks = res.get("tracks") if isinstance(res, dict) else getattr(res, "tracks", None)
        out: list[Track] = []
        for item in raw_tracks or []:
            tr = _media_track_to_track(item, requested_by=requested_by)
            if tr is not None:
                out.append(tr)
                if len(out) >= cap:
                    break
        return out

    async def search_tracks(
        self,
        query: str,
        *,
        requested_by: str = "",
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        quality: str = "LOSSLESS",
        limit: int = 5,
    ) -> list[Track]:
        return await asyncio.to_thread(
            self._search_tracks_sync,
            query,
            requested_by,
            tidal_token,
            tidal_refresh_token,
            quality,
            limit,
        )


_TIDAL_MANAGER = TidalSessionManager()

async def resolve_tidal_collection(
    raw: str,
    *,
    requested_by: str = "",
    tidal_token: str = "",
    tidal_refresh_token: str = "",
    tidal_quality: str = "LOSSLESS",
    tidal_manager: TidalSessionManager | None = None,
    limit: int = 25,
) -> list[Track]:
    """Expand a Tidal album, playlist, or mix URL/URI into canonical `tidal:<id>` tracks."""
    ref = parse_tidal_ref(raw)
    if not ref or ref[0] not in ("album", "playlist", "mix"):
        return []
    mgr = tidal_manager or _TIDAL_MANAGER
    return await mgr.resolve_collection(
        ref[0],
        ref[1],
        requested_by=requested_by,
        tidal_token=tidal_token,
        tidal_refresh_token=tidal_refresh_token,
        quality=tidal_quality,
        limit=limit,
    )
