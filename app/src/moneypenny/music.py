"""Music library, queue controller, lyrics, and unified YouTube/Stream/Tidal/Spotify resolvers."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from moneypenny.config import AppSettings
from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient

if TYPE_CHECKING:
    from moneypenny.tidal import TidalBridge

log = logging.getLogger(__name__)


def _fs_text(value: str) -> str:
    """Turn filesystem surrogate escapes (cp1252 bytes) into real Unicode."""
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        return value.encode("utf-8", "surrogateescape").decode("cp1252")
    return value


AUDIO_EXTENSIONS = {".mp3", ".flac", ".opus", ".ogg", ".m4a", ".wav", ".aac", ".webm"}
_BLOCKED_HOSTS = {
    "localhost",
    "metadata.google.internal",
    "metadata",
    "host.docker.internal",
    "ollama",
    "teamspeak",
}
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


@dataclass(slots=True)
class Track:
    track_key: str
    platform: str  # "local" | "youtube" | "stream"
    source: str
    title: str
    artist: str = ""
    album: str = ""
    genre: str = ""
    duration_sec: float = 0.0
    requested_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_now_playing_line(title: str, artist: str = "", album: str = "") -> str:
    """Channel line the v1 bot posted when a track started."""
    name = title.strip() or "Unknown"
    who = artist.strip()
    record = album.strip()
    line = f"♪ Now Playing: {name}"
    if who:
        line += f" - {who}"
    if record:
        line += f" [{record}]"
    return line


def _is_rfc1918_lan_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        o = ip.packed
        return o[0] == 10 or (o[0] == 172 and 16 <= o[1] <= 31) or (o[0] == 192 and o[1] == 168)
    return (ip.packed[0] & 0xFE) == 0xFC


def _ip_permitted(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_lan: bool,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    if ip.is_private or ip.is_reserved:
        return bool(allow_lan and _is_rfc1918_lan_ip(ip))
    return True


def _effective_lan_policy(
    allow_lan: bool,
    allowed_hosts: list[str] | None,
) -> tuple[bool, set[str]]:
    env_lan = os.environ.get("STREAM_ALLOW_LAN", "").strip().lower() in ("1", "true", "yes", "on")
    hosts = {h.strip().lower().rstrip(".") for h in (allowed_hosts or []) if h.strip()}
    for h in os.environ.get("STREAM_ALLOWED_HOSTS", "").split(","):
        hc = h.strip().strip("[]").lower().rstrip(".")
        if hc:
            hosts.add(hc)
    return bool(allow_lan or env_lan), hosts


def _validate_url_host_literal(url: str) -> tuple[str, int] | None:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTS or host.endswith(".localhost"):
        return None
    return host, parsed.port or 443


def is_safe_public_url(
    url: str,
    *,
    allow_lan: bool = False,
    allowed_hosts: list[str] | None = None,
) -> bool:
    """Synchronous defense-in-depth SSRF check paired with Rust `url_guard.rs` (`S6`)."""
    eff_lan, eff_hosts = _effective_lan_policy(allow_lan, allowed_hosts)
    hp = _validate_url_host_literal(url)
    if hp is None:
        return False
    host, port = hp
    if host in eff_hosts:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return _ip_permitted(ip, allow_lan=eff_lan)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not _ip_permitted(ip, allow_lan=eff_lan):
            return False
    return bool(infos)


async def is_safe_public_url_async(
    url: str,
    *,
    allow_lan: bool = False,
    allowed_hosts: list[str] | None = None,
) -> bool:
    """Non-blocking async DNS SSRF check (`B8` + `S6`)."""
    eff_lan, eff_hosts = _effective_lan_policy(allow_lan, allowed_hosts)
    hp = _validate_url_host_literal(url)
    if hp is None:
        return False
    host, port = hp
    if host in eff_hosts:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return _ip_permitted(ip, allow_lan=eff_lan)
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
        if not _ip_permitted(ip, allow_lan=eff_lan):
            return False
    return bool(infos)


def match_blocked_genre(genre_haystack: str, blocked_genres: list[str]) -> str | None:
    """Word-boundary genre blocklist matcher (`S5`) — prevents substring false positives."""
    hay = genre_haystack.strip().lower()
    if not hay or not blocked_genres:
        return None
    for raw in blocked_genres:
        bg = raw.strip().lower()
        if not bg:
            continue
        # Handle punctuation tokens like "r&b" explicitly alongside word boundaries
        pattern = r"(?<![a-z0-9])" + re.escape(bg) + r"(?![a-z0-9])"
        if re.search(pattern, hay):
            return raw.strip()
    return None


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
            title, artist, album, genre, dur = self._read_tags(resolved)
            # Linux names from Windows rips are often cp1252. Python exposes the
            # raw bytes as lone surrogates, and sqlite then aborts the whole ! command.
            key = f"local:{_fs_text(rel.as_posix())}"
            found.append(
                Track(
                    track_key=key,
                    platform="local",
                    source=_fs_text(str(resolved)),
                    title=_fs_text(title or resolved.stem),
                    artist=_fs_text(artist),
                    album=_fs_text(album),
                    genre=_fs_text(genre),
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
    def _read_tags(path: Path) -> tuple[str, str, str, str, float]:
        try:
            import mutagen

            audio = mutagen.File(str(path), easy=True)
            if audio is None:
                return path.stem, "", "", "", 0.0
            title = str(audio.get("title", [path.stem])[0])
            artist = str(audio.get("artist", [""])[0])
            album = str(audio.get("album", [""])[0])
            genre = str(audio.get("genre", [""])[0])
            dur = float(getattr(audio.info, "length", 0.0) or 0.0)
            return title, artist, album, genre, dur
        except Exception:
            return path.stem, "", "", "", 0.0


_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}
_X_TWITTER_HOSTS = {
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "m.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "m.twitter.com",
    "t.co",
    "www.t.co",
    "amp.twimg.com",
}
_X_TWITTER_PROXY_SUFFIXES = ("fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com", "twittpr.com")
_X_STATUS_PATH_RE = re.compile(
    r"^/(?:i/web/|i/|(?P<user>[A-Za-z0-9_]{1,30})/)?status(?:es)?/(?P<id>\d{1,25})(?:/(?P<kind>video|photo)/(?P<index>\d{1,3}))?/?$"
)
_TS_BBCODE_URL_RE = re.compile(r"^\[url=(https?://[^\]\s]+)\](.*?)\[/url\]$", re.IGNORECASE | re.DOTALL)
_TS_BBCODE_SIMPLE_URL_RE = re.compile(r"^\[url\](https?://[^\[\]\s]+)\[/url\]$", re.IGNORECASE)
_ANGLE_URL_RE = re.compile(r"^<(https?://[^>\s]+)>$")


def unwrap_chat_url(raw: str) -> str:
    """Strip TeamSpeak `[URL]` BBCode or `<...>` angle-bracket wrappers around a URL."""
    s = raw.strip()
    if m := _TS_BBCODE_URL_RE.match(s):
        return m.group(1).strip()
    if m := _TS_BBCODE_SIMPLE_URL_RE.match(s):
        return m.group(1).strip()
    if m := _ANGLE_URL_RE.match(s):
        return m.group(1).strip()
    return s


def _is_x_twitter_proxy_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    return any(h == suffix or h.endswith(f".{suffix}") for suffix in _X_TWITTER_PROXY_SUFFIXES)


def _is_x_twitter_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    return h in _X_TWITTER_HOSTS or _is_x_twitter_proxy_host(h)


def _is_bandcamp_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    return h == "bandcamp.com" or h.endswith(".bandcamp.com")


def normalize_x_twitter_url(raw: str) -> str:
    """Unwrap chat wrappers and canonicalize X/Twitter & embed-proxy URLs to `https://x.com/...`."""
    cleaned = unwrap_chat_url(raw)
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return cleaned
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.port is not None:
        return cleaned
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_x_twitter_host(host) or host in ("t.co", "www.t.co", "amp.twimg.com"):
        return cleaned
    m = _X_STATUS_PATH_RE.match(parsed.path or "")
    if m:
        user = m.group("user") or "i"
        twid = m.group("id")
        kind = m.group("kind")
        index = m.group("index")
        suffix = f"/{kind}/{index}" if kind and index else ""
        return f"https://x.com/{user}/status/{twid}{suffix}"
    return f"https://x.com{parsed.path or '/'}"


def _ytdlp_cookies_args() -> list[str]:
    cookies_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if cookies_path and Path(cookies_path).is_file():
        return ["--cookies", cookies_path]
    return []


async def _resolve_x_twitter_fxtwitter(url: str, *, requested_by: str = "") -> Track | None:
    """Zero-cookie fallback via api.fxtwitter.com when yt-dlp fails on X/Twitter URLs."""
    target = normalize_x_twitter_url(url)
    host, path = _url_host_and_path(target)
    if host in ("t.co", "www.t.co"):
        if not await is_safe_public_url_async(target):
            return None
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=False) as client:
                resp = await client.get(target)
            loc = resp.headers.get("location", "").strip()
            if not loc:
                return None
            target = normalize_x_twitter_url(loc)
            host, path = _url_host_and_path(target)
        except Exception as exc:
            log.debug("t.co redirect lookup failed: %s", exc)
            return None

    m = _X_STATUS_PATH_RE.match(path)
    if not m:
        return None
    twid = m.group("id")
    index = max(1, int(m.group("index") or "1"))
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            res = await client.get(f"https://api.fxtwitter.com/status/{twid}")
        if res.status_code != 200:
            return None
        data = res.json()
    except Exception as exc:
        log.warning("fxtwitter fallback failed for %s: %s", twid, exc)
        return None

    tweet = data.get("tweet") or {}
    quote_media = (tweet.get("quote") or {}).get("media") or {}
    videos = (tweet.get("media") or {}).get("videos") or quote_media.get("videos") or []
    if not isinstance(videos, list) or len(videos) < index:
        return None
    chosen = videos[index - 1]
    if not isinstance(chosen, dict):
        return None
    stream_url = str(chosen.get("url") or "").strip()
    stream_host, _ = _url_host_and_path(stream_url)
    if not (stream_host == "twimg.com" or stream_host.endswith(".twimg.com")):
        return None
    if not await is_safe_public_url_async(stream_url):
        return None

    author = tweet.get("author") or {}
    artist = str(author.get("name") or author.get("screen_name") or "").strip()
    raw_text = re.sub(r"https?://\S+", "", str(tweet.get("text") or "")).replace("\n", " ")
    raw_text = re.sub(r"\s+", " ", raw_text).strip()
    if len(raw_text) > 96:
        raw_text = raw_text[:95].rstrip() + "..."
    title = raw_text or f"X Video ({twid})"
    track_key = f"x:{twid}" + (f":{index}" if index > 1 else "")
    return Track(
        track_key=track_key,
        platform="x",
        source=stream_url,
        title=title,
        artist=artist,
        album="X (Twitter)",
        duration_sec=float(chosen.get("duration") or 0.0),
        requested_by=requested_by,
    )


async def resolve_youtube(query_or_url: str, *, requested_by: str = "") -> Track | None:
    """Resolve a YouTube, X/Twitter, or Bandcamp URL (or YouTube search) via yt-dlp (`B6`).

    Stores the canonical watch/post URL on `Track.source` so queued and playlist tracks
    never expire on signed CDN links; Rust `MediaEngine` pipes `yt-dlp -> ffmpeg` fresh
    at playback time.
    """
    q = normalize_x_twitter_url(unwrap_chat_url(query_or_url))
    if not q or q.startswith("-"):
        return None
    is_url = bool(re.match(r"^https?://", q))
    q_host, _ = _url_host_and_path(q) if is_url else ("", "")
    target = q if is_url else f"ytsearch1:{q}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp",
            "--ignore-config",
            "--no-playlist",
            "--playlist-items",
            "1",
            "--no-warnings",
            *_ytdlp_cookies_args(),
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
        if is_url and _is_x_twitter_host(q_host):
            return await _resolve_x_twitter_fxtwitter(q, requested_by=requested_by)
        return None
    if proc.returncode != 0 or not stdout:
        if is_url and _is_x_twitter_host(q_host):
            return await _resolve_x_twitter_fxtwitter(q, requested_by=requested_by)
        return None
    first_line = stdout.decode("utf-8", errors="replace").splitlines()[0]
    info = json.loads(first_line)
    raw_id = str(info.get("id") or "").strip()
    display_id = str(info.get("display_id") or "").strip()
    extractor = str(info.get("extractor") or info.get("extractor_key") or "").strip().lower()
    webpage_url = normalize_x_twitter_url(str(info.get("webpage_url") or "").strip())
    web_host, _ = _url_host_and_path(webpage_url) if webpage_url else ("", "")
    stream_url = info.get("url")
    cats = info.get("categories") or []
    genre_str = str(info.get("genre") or (", ".join(str(c) for c in cats) if isinstance(cats, list) else ""))
    artist = str(info.get("uploader") or info.get("artist") or info.get("uploader_id") or "").strip()
    raw_title = str(info.get("title") or "").strip()

    is_yt = (
        "youtube" in extractor
        or web_host in _YOUTUBE_HOSTS
        or (not is_url and not extractor and not web_host)
    )
    if is_yt:
        if not _YT_ID_RE.match(raw_id):
            return None
        return Track(
            track_key=f"youtube:{raw_id}",
            platform="youtube",
            source=f"https://www.youtube.com/watch?v={raw_id}",
            title=raw_title or raw_id,
            artist=artist,
            album=str(info.get("album") or ""),
            genre=genre_str,
            duration_sec=float(info.get("duration") or 0.0),
            requested_by=requested_by,
        )

    is_x = extractor.startswith("twitter") or _is_x_twitter_host(web_host) or _is_x_twitter_host(q_host)
    if is_x:
        if is_url and _is_x_twitter_host(q_host) and q_host not in ("t.co", "www.t.co"):
            canonical_source = q
        elif webpage_url and _is_x_twitter_host(web_host) and web_host not in ("t.co", "www.t.co"):
            canonical_source = webpage_url
        elif (display_id or raw_id).isdigit():
            canonical_source = f"https://x.com/i/status/{display_id or raw_id}"
        elif isinstance(stream_url, str) and await is_safe_public_url_async(stream_url):
            canonical_source = stream_url
        else:
            return None
        vid = raw_id or display_id or hashlib.sha256(canonical_source.encode()).hexdigest()[:12]
        title = raw_title
        if artist and title.startswith(f"{artist} - "):
            title = title[len(artist) + 3 :].strip()
        if not title:
            title = f"X Video ({display_id or vid})"
        return Track(
            track_key=f"x:{vid}",
            platform="x",
            source=canonical_source,
            title=title,
            artist=artist,
            album=str(info.get("album") or "X (Twitter)"),
            genre=genre_str,
            duration_sec=float(info.get("duration") or 0.0),
            requested_by=requested_by,
        )

    is_bc = "bandcamp" in extractor or _is_bandcamp_host(web_host) or _is_bandcamp_host(q_host)
    if is_bc:
        canonical_source = webpage_url or q
        if not canonical_source or not await is_safe_public_url_async(canonical_source):
            return None
        vid = hashlib.sha256(canonical_source.encode()).hexdigest()[:12]
        return Track(
            track_key=f"bandcamp:{vid}",
            platform="bandcamp",
            source=canonical_source,
            title=raw_title or vid,
            artist=artist,
            album=str(info.get("album") or "Bandcamp"),
            genre=genre_str,
            duration_sec=float(info.get("duration") or 0.0),
            requested_by=requested_by,
        )

    if isinstance(stream_url, str) and await is_safe_public_url_async(stream_url):
        vid = hashlib.sha256(stream_url.encode()).hexdigest()[:12]
        return Track(
            track_key=f"youtube:{vid}",
            platform="youtube",
            source=stream_url,
            title=raw_title or vid,
            artist=artist,
            album=str(info.get("album") or ""),
            genre=genre_str,
            duration_sec=float(info.get("duration") or 0.0),
            requested_by=requested_by,
        )
    return None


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
    tidal: TidalBridge | None = None,
) -> Track | None:
    """Resolve Spotify or Tidal track URLs/URIs non-blockingly via oEmbed/TidalBridge."""
    from moneypenny.config import MusicSettings
    from moneypenny.tidal import TidalBridge, is_spotify_url_or_ref, is_tidal_url_or_ref

    cleaned = unwrap_chat_url(url)
    if is_spotify_url_or_ref(cleaned):
        spotify_url = cleaned
        if cleaned.lower().startswith("spotify:track:"):
            sid = cleaned.split(":", 2)[2].strip()
            if sid:
                spotify_url = f"https://open.spotify.com/track/{sid}"
        host, path = _url_host_and_path(spotify_url)
        if host.endswith("spotify.com") and path.startswith("/track/"):
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    res = await client.get("https://open.spotify.com/oembed", params={"url": spotify_url})
                    if res.status_code == 200:
                        data = res.json()
                        title = str(data.get("title") or "").strip()
                        if title:
                            return await resolve_youtube(title, requested_by=requested_by)
            except Exception as exc:
                log.warning("Spotify oEmbed resolve failed: %s", exc)
        return None

    if is_tidal_url_or_ref(cleaned):
        if tidal is not None:
            return await tidal.resolve_track(cleaned, requested_by=requested_by)
        tmp_bridge = TidalBridge(Path.cwd() / "data", MusicSettings, tidal_token=tidal_token)
        try:
            return await tmp_bridge.resolve_track(cleaned, requested_by=requested_by)
        finally:
            await tmp_bridge.close()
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
        *,
        get_settings: Callable[[], AppSettings] | None = None,
        tidal: TidalBridge | None = None,
    ) -> None:
        self.db = db
        self.ipc = ipc
        self.library = library
        self._get_settings = get_settings or db.get_settings
        self.tidal = tidal
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.paused: bool = False
        self.volume: float = self._get_settings().default_volume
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

    def check_genre_allowed(self, track: Track) -> tuple[bool, str]:
        blocked = self._get_settings().music.blocked_genres
        if not blocked:
            return True, ""
        tags = self.db.get_track_tags(track.track_key) or {}
        hay = " ".join(
            part
            for part in (
                track.genre,
                str(tags.get("genre") or ""),
                str(tags.get("subgenre") or ""),
            )
            if part
        )
        hit = match_blocked_genre(hay, blocked)
        if hit:
            return False, f"Track `{track.title}` skipped (blocked genre: `{hit}`)."
        return True, ""

    async def resolve_tracks(self, query: str, *, requested_by: str = "", tidal_token: str = "") -> list[Track]:
        from moneypenny.tidal import is_spotify_url_or_ref, is_tidal_url_or_ref, parse_tidal_ref

        raw_unwrapped = unwrap_chat_url(query)
        if not raw_unwrapped:
            return []
        if is_tidal_url_or_ref(raw_unwrapped):
            parsed = parse_tidal_ref(raw_unwrapped)
            if parsed is not None and parsed[0] in ("album", "playlist"):
                if self.tidal is not None:
                    return await self.tidal.resolve_collection(raw_unwrapped, requested_by=requested_by)
                return []
            if parsed is not None and parsed[0] == "track":
                t = await resolve_spotify_or_tidal(
                    raw_unwrapped,
                    requested_by=requested_by,
                    tidal_token=tidal_token,
                    tidal=self.tidal,
                )
                return [t] if t is not None else []
            return []
        if is_spotify_url_or_ref(raw_unwrapped):
            t = await resolve_spotify_or_tidal(
                raw_unwrapped,
                requested_by=requested_by,
                tidal_token=tidal_token,
                tidal=self.tidal,
            )
            return [t] if t is not None else []
        t = await self._resolve_non_drm_query(raw_unwrapped, requested_by=requested_by)
        return [t] if t is not None else []

    async def resolve_query(self, query: str, *, requested_by: str = "", tidal_token: str = "") -> Track | None:
        tracks = await self.resolve_tracks(query, requested_by=requested_by, tidal_token=tidal_token)
        return tracks[0] if tracks else None

    async def _resolve_non_drm_query(self, query: str, *, requested_by: str = "") -> Track | None:
        q = normalize_x_twitter_url(unwrap_chat_url(query))
        if not q:
            return None
        # Direct exact local track_key lookup (used by Console buttons so quotes/apostrophes never break)
        if q.startswith("local:"):
            exact = self.library.get_by_key(q)
            if exact is not None:
                return Track(
                    track_key=exact.track_key,
                    platform=exact.platform,
                    source=exact.source,
                    title=exact.title,
                    artist=exact.artist,
                    album=exact.album,
                    genre=exact.genre,
                    duration_sec=exact.duration_sec,
                    requested_by=requested_by,
                )
        music_cfg = self._get_settings().music
        host, _path = _url_host_and_path(q)
        if host:
            if host in _YOUTUBE_HOSTS or _is_x_twitter_host(host) or _is_bandcamp_host(host):
                return await resolve_youtube(q, requested_by=requested_by)
            if not await is_safe_public_url_async(
                q,
                allow_lan=music_cfg.allow_lan_streams,
                allowed_hosts=music_cfg.allowed_stream_hosts,
            ):
                return None
            h = hashlib.sha256(q.encode()).hexdigest()[:12]
            return Track(
                track_key=f"stream:{h}",
                platform="stream",
                source=q,
                title=urlparse(q).path.rsplit("/", 1)[-1] or host,
                requested_by=requested_by,
            )
        # Prefer tag phrase match, then local library filename/ID3 match ("local-first")
        tag_keys = self.db.search_track_keys_by_tags(q, limit=5)
        for tk in tag_keys:
            local_t = self.library.get_by_key(tk)
            if local_t is not None and not self.db.is_blacklisted(local_t.track_key):
                return Track(
                    track_key=local_t.track_key,
                    platform=local_t.platform,
                    source=local_t.source,
                    title=local_t.title,
                    artist=local_t.artist,
                    album=local_t.album,
                    genre=local_t.genre,
                    duration_sec=local_t.duration_sec,
                    requested_by=requested_by,
                )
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
                genre=t.genre,
                duration_sec=t.duration_sec,
                requested_by=requested_by,
            )
        return await resolve_youtube(q, requested_by=requested_by)

    async def enqueue(self, track: Track, *, play_now: bool = False) -> tuple[bool, str]:
        if self.db.is_blacklisted(track.track_key):
            return False, f"Track `{track.title}` is blacklisted."
        ok_genre, genre_msg = self.check_genre_allowed(track)
        if not ok_genre:
            return False, genre_msg
        if play_now or self.current is None:
            if play_now and self.current is not None:
                self.queue.appendleft(track)
                await self.play_next()
            else:
                await self._start_track(track, had_previous=False)
            return True, f"Now playing: **{track.title}**" + (f" — {track.artist}" if track.artist else "")
        self.queue.append(track)
        await self._notify_change()
        return True, f"Queued (#{len(self.queue)}): **{track.title}**"

    async def _start_track(self, track: Track, *, had_previous: bool = False) -> None:
        from moneypenny.tidal import is_tidal_url_or_ref

        play_source = track.source
        if track.platform == "tidal" or is_tidal_url_or_ref(play_source):
            resolved_url = await self.tidal.resolve_playback_url(track) if self.tidal is not None else None
            if not resolved_url:
                log.warning(
                    "Could not resolve playable Tidal stream for %s (%s); advancing queue",
                    track.title,
                    track.track_key,
                )
                await self.play_next()
                return
            play_source = resolved_url

        music_cfg = self._get_settings().music
        audio_filter = "loudnorm=I=-16:TP=-1.5:LRA=11" if music_cfg.loudnorm else None
        crossfade = music_cfg.crossfade_ms if had_previous else 0
        self.current = track
        self.paused = False
        await self.ipc.set_volume(self.volume)
        await self.ipc.play(
            track.track_key,
            play_source,
            audio_filter=audio_filter,
            crossfade_ms=crossfade,
        )
        self.db.record_play(track.track_key, track.title, track.artist, track.album, track.platform)
        await self._notify_change()

    async def play_next(self) -> Track | None:
        had_prev = self.current is not None
        while self.queue:
            nxt = self.queue.popleft()
            if self.db.is_blacklisted(nxt.track_key):
                continue
            ok_genre, _ = self.check_genre_allowed(nxt)
            if not ok_genre:
                continue
            await self._start_track(nxt, had_previous=had_prev)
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
