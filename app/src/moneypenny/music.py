"""Music library, queue controller, lyrics, and unified YouTube/Stream/Tidal/Spotify resolvers."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import socket
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".mp3", ".flac", ".opus", ".ogg", ".m4a", ".wav", ".aac", ".webm"}
_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata", "host.docker.internal"}


@dataclass(slots=True)
class Track:
    track_key: str
    platform: str  # "local" | "youtube" | "stream"
    source: str
    title: str
    artist: str = ""
    album: str = ""
    duration_sec: float = 0.0
    requested_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def _validate_url_host_literal(url: str) -> tuple[str, int] | None:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTS or host.endswith(".localhost"):
        return None
    return host, parsed.port or 443


def is_safe_public_url(url: str) -> bool:
    """Synchronous defense-in-depth SSRF check (paired with Rust's url_guard)."""
    hp = _validate_url_host_literal(url)
    if hp is None:
        return False
    host, port = hp
    try:
        ip = ipaddress.ip_address(host)
        return not _ip_is_blocked(ip)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _ip_is_blocked(ip):
            return False
    return bool(infos)


async def is_safe_public_url_async(url: str) -> bool:
    """Non-blocking async SSRF check for FastAPI / asyncio handlers."""
    hp = _validate_url_host_literal(url)
    if hp is None:
        return False
    host, port = hp
    try:
        ip = ipaddress.ip_address(host)
        return not _ip_is_blocked(ip)
    except ValueError:
        pass
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=2.0,
        )
    except (OSError, TimeoutError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _ip_is_blocked(ip):
            return False
    return bool(infos)


class LocalLibrary:
    """Canonical-contained local music directory scanner + ID3/Vorbis tag reader."""

    def __init__(self, music_dir: Path) -> None:
        self.music_dir = Path(music_dir).resolve()
        self._tracks: list[Track] = []

    def safe_resolve(self, rel_or_abs: str | Path) -> Path | None:
        try:
            candidate = Path(rel_or_abs)
            if not candidate.is_absolute():
                candidate = self.music_dir / candidate
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(self.music_dir)
            return resolved if resolved.is_file() else None
        except (OSError, ValueError):
            return None

    def scan(self) -> list[Track]:
        if not self.music_dir.is_dir():
            self._tracks = []
            return []
        found: list[Track] = []
        for path in sorted(self.music_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            try:
                resolved = path.resolve(strict=True)
                rel = resolved.relative_to(self.music_dir)
            except (OSError, ValueError):
                continue
            title, artist, album, dur = self._read_tags(resolved)
            key = f"local:{rel.as_posix()}"
            found.append(
                Track(
                    track_key=key,
                    platform="local",
                    source=str(resolved),
                    title=title or resolved.stem,
                    artist=artist,
                    album=album,
                    duration_sec=dur,
                )
            )
        self._tracks = found
        return found

    @property
    def tracks(self) -> list[Track]:
        if not self._tracks and self.music_dir.is_dir():
            self.scan()
        return self._tracks

    def search(self, query: str, limit: int = 25) -> list[Track]:
        q = query.strip().lower()
        if not q:
            return self.tracks[:limit]
        tokens = [t for t in q.split() if t]
        scored: list[tuple[int, Track]] = []
        for t in self.tracks:
            hay = f"{t.title} {t.artist} {t.album} {t.track_key}".lower()
            if all(tok in hay for tok in tokens):
                score = 2 if q in t.title.lower() else 1
                scored.append((score, t))
        scored.sort(key=lambda x: (-x[0], x[1].title.lower()))
        return [t for _, t in scored[:limit]]

    def get_by_key(self, track_key: str) -> Track | None:
        for t in self.tracks:
            if t.track_key == track_key:
                return t
        return None

    @staticmethod
    def _read_tags(path: Path) -> tuple[str, str, str, float]:
        try:
            import mutagen

            audio = mutagen.File(str(path), easy=True)
            if audio is None:
                return path.stem, "", "", 0.0
            title = str(audio.get("title", [path.stem])[0])
            artist = str(audio.get("artist", [""])[0])
            album = str(audio.get("album", [""])[0])
            dur = float(getattr(audio.info, "length", 0.0) or 0.0)
            return title, artist, album, dur
        except Exception:
            return path.stem, "", "", 0.0


async def resolve_youtube(query_or_url: str, *, requested_by: str = "") -> Track | None:
    """Resolve a YouTube URL or search query via yt-dlp without shell interpolation."""
    q = query_or_url.strip()
    if not q or q.startswith("-"):
        return None
    target = q if re.match(r"^https?://", q) else f"ytsearch1:{q}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "-f",
            "bestaudio/best",
            "-j",
            "--",
            target,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    except (FileNotFoundError, TimeoutError, OSError) as exc:
        log.warning("yt-dlp resolve failed: %s", exc)
        return None
    if proc.returncode != 0 or not stdout:
        return None
    first_line = stdout.decode("utf-8", errors="replace").splitlines()[0]
    info = json.loads(first_line)
    stream_url = info.get("url")
    if not isinstance(stream_url, str) or not await is_safe_public_url_async(stream_url):
        return None
    vid = str(info.get("id") or hashlib.sha256(stream_url.encode()).hexdigest()[:12])
    return Track(
        track_key=f"youtube:{vid}",
        platform="youtube",
        source=stream_url,
        title=str(info.get("title") or vid),
        artist=str(info.get("uploader") or info.get("artist") or ""),
        album=str(info.get("album") or ""),
        duration_sec=float(info.get("duration") or 0.0),
        requested_by=requested_by,
    )


_SPOTIFY_HOSTS = {"open.spotify.com"}
_TIDAL_HOSTS = {"tidal.com", "www.tidal.com", "listen.tidal.com"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def _url_host_and_path(url: str) -> tuple[str, str]:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return "", ""
    if parsed.scheme not in ("http", "https"):
        return "", ""
    return (parsed.hostname or "").lower(), parsed.path or ""


async def resolve_spotify_or_tidal(
    url: str,
    *,
    requested_by: str = "",
    tidal_token: str = "",
) -> Track | None:
    """Resolve Spotify or Tidal track URLs in-process (replaces legacy bridge containers)."""
    cleaned = url.strip()
    host, path = _url_host_and_path(cleaned)
    if host in _SPOTIFY_HOSTS and path.startswith("/track/"):
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.get("https://open.spotify.com/oembed", params={"url": cleaned})
                if res.status_code == 200:
                    data = res.json()
                    title = str(data.get("title") or "").strip()
                    if title:
                        return await resolve_youtube(title, requested_by=requested_by)
        except Exception as exc:
            log.warning("Spotify oEmbed resolve failed: %s", exc)
        return None

    if host in _TIDAL_HOSTS:
        if tidal_token:
            try:
                import tidalapi  # type: ignore[import-untyped]

                m = re.search(r"/track/(\d+)", path)
                if m:
                    session = tidalapi.Session()
                    session.load_oauth_session("Bearer", tidal_token, None, None)
                    t = session.track(int(m.group(1)))
                    stream_url = t.get_url()
                    if stream_url and await is_safe_public_url_async(stream_url):
                        return Track(
                            track_key=f"stream:tidal:{m.group(1)}",
                            platform="stream",
                            source=stream_url,
                            title=str(t.name),
                            artist=str(getattr(t.artist, "name", "")),
                            duration_sec=float(t.duration or 0.0),
                            requested_by=requested_by,
                        )
            except Exception as exc:
                log.warning("Tidal HiFi resolve failed, falling back to search: %s", exc)
        return None
    return None


async def fetch_lyrics(title: str, artist: str = "") -> str | None:
    """Look up plain/synced lyrics via LRCLIB."""
    params: dict[str, str] = {"track_name": title.strip()}
    if artist.strip():
        params["artist_name"] = artist.strip()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.get("https://lrclib.net/api/get", params=params)
            if res.status_code == 200:
                data = res.json()
                text = data.get("plainLyrics") or data.get("syncedLyrics")
                if isinstance(text, str) and text.strip():
                    return text.strip()
    except Exception as exc:
        log.debug("LRCLIB lookup failed: %s", exc)
    return None


class MusicController:
    """Single-bot music queue and playback coordinator over `MediaIpcClient`."""

    def __init__(
        self,
        db: Database,
        ipc: MediaIpcClient,
        library: LocalLibrary,
    ) -> None:
        self.db = db
        self.ipc = ipc
        self.library = library
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.paused: bool = False
        self.volume: float = db.get_settings().default_volume
        self._on_change_callbacks: list[Any] = []
        self._on_idle_callbacks: list[Any] = []

    def on_change(self, cb: Any) -> None:
        self._on_change_callbacks.append(cb)

    def on_idle(self, cb: Any) -> None:
        self._on_idle_callbacks.append(cb)

    async def _notify_change(self) -> None:
        for cb in self._on_change_callbacks:
            res = cb()
            if asyncio.iscoroutine(res):
                await res

    def snapshot(self) -> dict[str, Any]:
        return {
            "playing": self.current is not None,
            "paused": self.paused,
            "volume": self.volume,
            "current": self.current.to_dict() if self.current else None,
            "queue": [t.to_dict() for t in self.queue],
            "queue_len": len(self.queue),
        }

    async def resolve_query(self, query: str, *, requested_by: str = "", tidal_token: str = "") -> Track | None:
        q = query.strip()
        if not q:
            return None
        host, _path = _url_host_and_path(q)
        if host in _SPOTIFY_HOSTS or host in _TIDAL_HOSTS:
            t = await resolve_spotify_or_tidal(q, requested_by=requested_by, tidal_token=tidal_token)
            if t:
                return t
        if host:
            if host in _YOUTUBE_HOSTS:
                return await resolve_youtube(q, requested_by=requested_by)
            if not await is_safe_public_url_async(q):
                return None
            h = hashlib.sha256(q.encode()).hexdigest()[:12]
            return Track(
                track_key=f"stream:{h}",
                platform="stream",
                source=q,
                title=urlparse(q).path.rsplit("/", 1)[-1] or host,
                requested_by=requested_by,
            )
        # Prefer local library match first ("local-first")
        local_matches = self.library.search(q, limit=1)
        if local_matches:
            t = local_matches[0]
            return Track(
                track_key=t.track_key,
                platform=t.platform,
                source=t.source,
                title=t.title,
                artist=t.artist,
                album=t.album,
                duration_sec=t.duration_sec,
                requested_by=requested_by,
            )
        return await resolve_youtube(q, requested_by=requested_by)

    async def enqueue(self, track: Track, *, play_now: bool = False) -> tuple[bool, str]:
        if self.db.is_blacklisted(track.track_key):
            return False, f"Track `{track.title}` is blacklisted."
        if play_now or self.current is None:
            if play_now and self.current is not None:
                self.queue.appendleft(track)
                await self.play_next()
            else:
                await self._start_track(track)
            return True, f"Now playing: **{track.title}**" + (f" — {track.artist}" if track.artist else "")
        self.queue.append(track)
        await self._notify_change()
        return True, f"Queued (#{len(self.queue)}): **{track.title}**"

    async def _start_track(self, track: Track) -> None:
        self.current = track
        self.paused = False
        await self.ipc.set_volume(self.volume)
        await self.ipc.play(track.track_key, track.source)
        self.db.record_play(track.track_key, track.title, track.artist, track.album, track.platform)
        await self._notify_change()

    async def play_next(self) -> Track | None:
        while self.queue:
            nxt = self.queue.popleft()
            if self.db.is_blacklisted(nxt.track_key):
                continue
            await self._start_track(nxt)
            return nxt
        self.current = None
        self.paused = False
        await self.ipc.stop_playback()
        await self._notify_change()
        for cb in self._on_idle_callbacks:
            res = cb()
            if asyncio.iscoroutine(res):
                await res
        return None

    async def handle_track_ended(self, track_id: str) -> None:
        if self.current and self.current.track_key == track_id:
            await self.play_next()

    async def stop(self) -> None:
        self.queue.clear()
        self.current = None
        self.paused = False
        await self.ipc.stop_playback()
        await self._notify_change()

    async def pause(self) -> bool:
        if self.current is None:
            return False
        self.paused = True
        await self.ipc.pause()
        await self._notify_change()
        return True

    async def resume(self) -> bool:
        if self.current is None:
            return False
        self.paused = False
        await self.ipc.resume()
        await self._notify_change()
        return True

    async def seek(self, seconds: float) -> bool:
        if self.current is None:
            return False
        await self.ipc.seek(max(0.0, seconds))
        return True

    async def set_volume(self, pct: float) -> float:
        self.volume = max(0.0, min(100.0, float(pct)))
        await self.ipc.set_volume(self.volume)
        await self._notify_change()
        return self.volume
