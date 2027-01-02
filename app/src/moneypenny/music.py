"""Music library, queue controller, lyrics, and unified YouTube/Stream/Tidal/Spotify resolvers."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import re
import socket
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from moneypenny.config import AppSettings
from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient, strip_lone_surrogates
from moneypenny.tidal import (
    _TIDAL_HOSTS,
    _TIDAL_MANAGER,
    TidalSessionManager,
    _extract_tidal_track_id,
    parse_tidal_ref,
    resolve_tidal_collection,
)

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
    platform: str  # "local" | "youtube" | "stream" | "tidal" | "x"
    source: str
    title: str
    artist: str = ""
    album: str = ""
    genre: str = ""
    duration_sec: float = 0.0
    requested_by: str = ""
    bpm: int | None = None
    musical_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        # Sanitize duration_sec: if not finite or negative, use 0.0
        dur = d.get("duration_sec", 0.0)
        if not math.isfinite(dur) or dur < 0:
            d["duration_sec"] = 0.0
        return d


def _track_from_dict(item: Any) -> Track | None:
    """Rebuild a track from the queue file. Drop entries that cannot be played."""
    if not isinstance(item, dict):
        return None
    key = item.get("track_key")
    source = item.get("source")
    title = item.get("title")
    if not isinstance(key, str) or not key:
        return None
    if not isinstance(source, str) or not source:
        return None
    if not isinstance(title, str) or not title:
        return None
    try:
        duration_sec = float(item.get("duration_sec", 0.0))
    except (TypeError, ValueError):
        duration_sec = 0.0
    # Sanitize: if not finite or negative, use 0.0
    if not math.isfinite(duration_sec) or duration_sec < 0:
        duration_sec = 0.0
    bpm_raw = item.get("bpm")
    bpm: int | None
    if bpm_raw is None or bpm_raw == "":
        bpm = None
    else:
        try:
            bpm = int(bpm_raw)
        except (TypeError, ValueError):
            bpm = None
    return Track(
        track_key=key,
        platform=str(item.get("platform") or ""),
        source=source,
        title=title,
        artist=str(item.get("artist") or ""),
        album=str(item.get("album") or ""),
        genre=str(item.get("genre") or ""),
        duration_sec=duration_sec,
        requested_by=str(item.get("requested_by") or ""),
        bpm=bpm,
        musical_key=str(item.get("musical_key") or ""),
    )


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
            title, artist, album, genre, dur, bpm, musical_key = self._read_tags(resolved)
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
                    bpm=bpm,
                    musical_key=_fs_text(musical_key),
                )
            )
        self._tracks = found
        return found

    def sync_tags_to_db(self, db: Database) -> int:
        seeded = 0
        for t in self.tracks:
            if t.genre or t.bpm is not None or t.musical_key:
                db.seed_embedded_track_tags(
                    t.track_key,
                    genre=t.genre,
                    bpm=t.bpm,
                    musical_key=t.musical_key,
                )
                seeded += 1
        return seeded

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
    def _read_tags(path: Path) -> tuple[str, str, str, str, float, int | None, str]:
        try:
            import mutagen

            audio = mutagen.File(str(path), easy=True)
            if audio is None:
                return path.stem, "", "", "", 0.0, None, ""
            title = str(audio.get("title", [path.stem])[0])
            artist = str(audio.get("artist", [""])[0])
            album = str(audio.get("album", [""])[0])
            genre = str(audio.get("genre", [""])[0])
            dur = float(getattr(audio.info, "length", 0.0) or 0.0)
            bpm: int | None = None
            raw_bpm_list = audio.get("bpm") or audio.get("tbpm") or []
            if raw_bpm_list:
                try:
                    parsed_bpm = round(float(str(raw_bpm_list[0]).strip()))
                    if 30 <= parsed_bpm <= 300:
                        bpm = parsed_bpm
                except (TypeError, ValueError):
                    bpm = None
            key_list = audio.get("initialkey") or audio.get("key") or []
            musical_key = str(key_list[0]).strip() if key_list else ""
            if not musical_key:
                raw_audio = mutagen.File(str(path), easy=False)
                if raw_audio is not None and hasattr(raw_audio, "get"):
                    for k_name in ("TKEY", "initialkey", "INITIALKEY"):
                        k_val = raw_audio.get(k_name)
                        if k_val:
                            if hasattr(k_val, "text") and k_val.text:
                                text_val = k_val.text[0]
                            elif isinstance(k_val, list):
                                text_val = k_val[0]
                            else:
                                text_val = k_val
                            musical_key = str(text_val).strip()
                            if musical_key:
                                break
            return title, artist, album, genre, dur, bpm, musical_key
        except Exception:
            return path.stem, "", "", "", 0.0, None, ""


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


async def search_youtube_tracks(query: str, *, limit: int = 5) -> list[Track]:
    """Search YouTube via yt-dlp flat playlist metadata without resolving expiring stream URLs."""
    q = query.strip()
    if not q or q.startswith("-"):
        return []
    count = max(1, min(20, int(limit)))
    try:
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp",
            "--ignore-config",
            "--flat-playlist",
            "--no-warnings",
            *_ytdlp_cookies_args(),
            "-j",
            "--",
            f"ytsearch{count}:{q}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    except (FileNotFoundError, TimeoutError, OSError) as exc:
        log.warning("yt-dlp search failed: %s", exc)
        return []
    if proc.returncode != 0 or not stdout:
        return []
    results: list[Track] = []
    for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            info = json.loads(line)
        except json.JSONDecodeError:
            continue
        vid = str(info.get("id") or "").strip()
        if not _YT_ID_RE.match(vid):
            continue
        results.append(
            Track(
                track_key=f"youtube:{vid}",
                platform="youtube",
                source=f"https://www.youtube.com/watch?v={vid}",
                title=str(info.get("title") or vid).strip(),
                artist=str(info.get("uploader") or info.get("channel") or "").strip(),
                duration_sec=float(info.get("duration") or 0.0),
            )
        )
    return results


async def download_youtube_to_library(
    video_id: str,
    music_dir: Path,
    *,
    db: Database | None = None,
    title: str = "",
    artist: str = "",
    duration: float = 0.0,
) -> Path | None:
    """Download a YouTube track into `{music_dir}/yt_saved/{video_id}.opus` with strict path containment."""
    vid = video_id.strip()
    if not _YT_ID_RE.match(vid):
        return None
    root_dir = Path(music_dir).resolve()
    yt_dir = (root_dir / "yt_saved").resolve()
    if os.path.commonpath([str(root_dir), str(yt_dir)]) != str(root_dir):
        return None
    yt_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(yt_dir / f"{vid}.%(ext)s")
    url = f"https://www.youtube.com/watch?v={vid}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp",
            "--ignore-config",
            "--no-playlist",
            "--no-warnings",
            *_ytdlp_cookies_args(),
            "-x",
            "--audio-format",
            "opus",
            "-o",
            out_template,
            "--",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=120.0)
    except (FileNotFoundError, TimeoutError, OSError) as exc:
        log.warning("yt-dlp download failed for %s: %s", vid, exc)
        return None
    if proc.returncode != 0:
        return None
    saved: Path | None = None
    for cand in sorted(yt_dir.glob(f"{vid}.*")):
        if cand.suffix.lower() not in AUDIO_EXTENSIONS or not cand.is_file():
            continue
        resolved = cand.resolve()
        if os.path.commonpath([str(yt_dir), str(resolved)]) == str(yt_dir):
            saved = resolved
            break
    if saved is None:
        return None
    if db is not None:
        db.upsert_yt_saved(vid, str(saved), title or vid, artist, int(duration) if duration else None)
    return saved


_SPOTIFY_HOSTS = {"open.spotify.com"}
_SPOTIFY_ID_RE = re.compile(r"^/(track|album|playlist)/([A-Za-z0-9]{10,40})")


class SpotifyApiClient:
    """Lightweight OAuth2 client-credentials Spotify Web API client with token cache."""

    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str, float]] = {}

    async def get_token(self, client_id: str, client_secret: str) -> str | None:
        cid = client_id.strip()
        csec = client_secret.strip()
        if not cid or not csec:
            return None
        cached = self._tokens.get(cid)
        now = time.monotonic()
        if cached and cached[1] > now + 30.0:
            return cached[0]
        basic = base64.b64encode(f"{cid}:{csec}".encode()).decode("ascii")
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.post(
                    "https://accounts.spotify.com/api/token",
                    headers={"Authorization": f"Basic {basic}"},
                    data={"grant_type": "client_credentials"},
                )
                if res.status_code != 200:
                    return None
                data = res.json()
                token = str(data.get("access_token") or "").strip()
                expires_in = float(data.get("expires_in") or 3600.0)
                if not token:
                    return None
                self._tokens[cid] = (token, now + expires_in)
                return token
        except Exception as exc:
            log.debug("Spotify token fetch failed: %s", exc)
            return None

    async def fetch_track(self, track_id: str, client_id: str, client_secret: str) -> tuple[str, str] | None:
        token = await self.get_token(client_id, client_secret)
        if not token:
            return None
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.get(
                    f"https://api.spotify.com/v1/tracks/{track_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if res.status_code != 200:
                    return None
                data = res.json()
                name = str(data.get("name") or "").strip()
                artists = [str(a.get("name") or "").strip() for a in (data.get("artists") or []) if isinstance(a, dict)]
                artist = ", ".join(a for a in artists if a)
                if name:
                    return name, artist
        except Exception as exc:
            log.debug("Spotify track API fetch failed: %s", exc)
        return None

    async def fetch_collection(
        self,
        kind: str,
        collection_id: str,
        client_id: str,
        client_secret: str,
        *,
        limit: int = 25,
    ) -> list[tuple[str, str]]:
        token = await self.get_token(client_id, client_secret)
        if not token:
            return []
        cap = max(1, min(50, int(limit)))
        endpoint = (
            f"https://api.spotify.com/v1/albums/{collection_id}/tracks"
            if kind == "album"
            else f"https://api.spotify.com/v1/playlists/{collection_id}/tracks"
        )
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(
                    endpoint,
                    params={"limit": cap},
                    headers={"Authorization": f"Bearer {token}"},
                )
                if res.status_code != 200:
                    return []
                items = res.json().get("items") or []
        except Exception as exc:
            log.debug("Spotify collection API fetch failed: %s", exc)
            return []
        out: list[tuple[str, str]] = []
        for entry in items[:cap]:
            if not isinstance(entry, dict):
                continue
            item = entry.get("track") if kind == "playlist" else entry
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            artists = [str(a.get("name") or "").strip() for a in (item.get("artists") or []) if isinstance(a, dict)]
            artist = ", ".join(a for a in artists if a)
            if name:
                out.append((name, artist))
        return out


_SPOTIFY_CLIENT = SpotifyApiClient()


def _url_host_and_path(url: str) -> tuple[str, str]:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return "", ""
    if parsed.scheme not in ("http", "https"):
        return "", ""
    return (parsed.hostname or "").lower(), parsed.path or ""




async def _resolve_tidal_oembed(
    url: str,
    *,
    requested_by: str = "",
    library: LocalLibrary | None = None,
) -> Track | None:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.get("https://oembed.tidal.com/", params={"url": url})
            if res.status_code == 200:
                data = res.json()
                title = str(data.get("title") or "").strip()
                author = str(data.get("author_name") or "").strip()
                if title:
                    return await _resolve_title_artist_local_or_yt(
                        title, author, requested_by=requested_by, library=library
                    )
    except Exception as exc:  # noqa: BLE001
        log.warning("Tidal oEmbed resolve failed (%s)", type(exc).__name__)
    return None


async def _resolve_title_artist_local_or_yt(
    title: str,
    artist: str,
    *,
    requested_by: str = "",
    library: LocalLibrary | None = None,
) -> Track | None:
    query = f"{artist} - {title}".strip(" -") if artist else title.strip()
    if library is not None and query:
        local = library.search(f"{title} {artist}".strip(), limit=1)
        if local:
            t = local[0]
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
                bpm=t.bpm,
                musical_key=t.musical_key,
            )
    if not query:
        return None
    return await resolve_youtube(query, requested_by=requested_by)


async def resolve_spotify_or_tidal(
    url: str,
    *,
    requested_by: str = "",
    tidal_token: str = "",
    tidal_refresh_token: str = "",
    tidal_quality: str = "LOSSLESS",
    tidal_manager: TidalSessionManager | None = None,
    spotify_client_id: str = "",
    spotify_client_secret: str = "",
    library: LocalLibrary | None = None,
) -> Track | None:
    """Resolve Spotify or Tidal track URLs/URIs in-process (non-blocking thread offload)."""
    cleaned = url.strip()
    host, path = _url_host_and_path(cleaned)
    if host in _SPOTIFY_HOSTS:
        m = _SPOTIFY_ID_RE.match(path)
        if m and m.group(1) == "track":
            sp_id = m.group(2)
            if spotify_client_id and spotify_client_secret:
                meta = await _SPOTIFY_CLIENT.fetch_track(sp_id, spotify_client_id, spotify_client_secret)
                if meta is not None:
                    resolved = await _resolve_title_artist_local_or_yt(
                        meta[0], meta[1], requested_by=requested_by, library=library
                    )
                    if resolved is not None:
                        return resolved
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    res = await client.get("https://open.spotify.com/oembed", params={"url": cleaned})
                    if res.status_code == 200:
                        data = res.json()
                        title = str(data.get("title") or "").strip()
                        if title:
                            return await _resolve_title_artist_local_or_yt(
                                title, "", requested_by=requested_by, library=library
                            )
            except Exception as exc:  # noqa: BLE001
                log.warning("Spotify oEmbed resolve failed (%s)", type(exc).__name__)
        return None

    t_ref = parse_tidal_ref(cleaned)
    if t_ref and t_ref[0] == "track" and t_ref[1].isdigit():
        mgr = tidal_manager or _TIDAL_MANAGER
        track = await mgr.resolve_track(
            int(t_ref[1]),
            requested_by=requested_by,
            tidal_token=tidal_token,
            tidal_refresh_token=tidal_refresh_token,
            quality=tidal_quality,
        )
        if track is not None:
            return track
        if cleaned.startswith(("http://", "https://")):
            return await _resolve_tidal_oembed(cleaned, requested_by=requested_by, library=library)
    return None




async def resolve_spotify_collection(
    url: str,
    *,
    requested_by: str = "",
    spotify_client_id: str = "",
    spotify_client_secret: str = "",
    library: LocalLibrary | None = None,
    limit: int = 25,
) -> list[Track]:
    """Resolve a Spotify album or playlist URL (up to `limit` tracks, local-first then YouTube)."""
    host, path = _url_host_and_path(url.strip())
    if host not in _SPOTIFY_HOSTS or not spotify_client_id or not spotify_client_secret:
        return []
    m = _SPOTIFY_ID_RE.match(path)
    if not m or m.group(1) not in ("album", "playlist"):
        return []
    entries = await _SPOTIFY_CLIENT.fetch_collection(
        m.group(1),
        m.group(2),
        spotify_client_id,
        spotify_client_secret,
        limit=limit,
    )
    resolved: list[Track] = []
    for title, artist in entries:
        tr = await _resolve_title_artist_local_or_yt(
            title, artist, requested_by=requested_by, library=library
        )
        if tr is not None:
            resolved.append(tr)
    return resolved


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


_VALID_MODES = ("seq", "loop", "random", "rloop")


class MusicController:
    """Single-bot music queue and playback coordinator over `MediaIpcClient`."""

    def __init__(
        self,
        db: Database,
        ipc: MediaIpcClient,
        library: LocalLibrary,
        *,
        get_settings: Callable[[], AppSettings] | None = None,
        tidal_manager: TidalSessionManager | None = None,
        tidal: Any | None = None,
        get_secrets: Callable[[], Any] | None = None,
    ) -> None:
        self.db = db
        self.ipc = ipc
        self.library = library
        self._get_settings = get_settings or db.get_settings
        self.tidal: Any = tidal_manager or tidal or _TIDAL_MANAGER
        self._get_secrets = get_secrets
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.paused: bool = False
        self.volume: float = self._get_settings().default_volume
        self.mode: str = "seq"
        self._prev_stack: deque[Track] = deque(maxlen=50)
        self._skip_voters: set[str] = set()
        self._karaoke_active: bool = False
        self._bg_save_tasks: set[asyncio.Task[Any]] = set()
        self._on_change_callbacks: list[Any] = []
        self._on_idle_callbacks: list[Any] = []
        self._queue_path = (
            None if getattr(db, "_is_memory", False) else Path(db.path).with_name("music-queue.json")
        )
        self._saved_current: Track | None = None
        self._saved_paused = False
        self._saved_pause_reason: str | None = None
        self.paused_reason: str | None = None
        self._resumed_saved_queue = False
        self._queue_armed = False
        self._load_queue()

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
            "mode": self.mode,
            "karaoke": self._karaoke_active,
            "current": self.current.to_dict() if self.current else None,
            "queue": [t.to_dict() for t in self.queue],
            "queue_len": len(self.queue),
        }

    def _load_queue(self) -> None:
        """Put a queue saved by the last process back. Does not start playback."""
        path = self._queue_path
        if path is None:
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, json.JSONDecodeError):
            log.warning("music queue file is unreadable, starting empty: %s", path)
            return
        if not isinstance(raw, dict):
            log.warning("music queue file is not an object, starting empty: %s", path)
            return
        items = raw.get("queue")
        if not isinstance(items, list):
            items = []
        loaded: list[Track] = []
        for item in items:
            track = _track_from_dict(item)
            if track is not None:
                loaded.append(track)
        self.queue = deque(loaded)
        self._saved_current = _track_from_dict(raw.get("current"))
        self._saved_paused = raw.get("paused") is True
        saved_reason = raw.get("paused_reason")
        if not self._saved_paused:
            saved_reason = None
        elif saved_reason not in ("user", "alone"):
            saved_reason = "user"
        self._saved_pause_reason = saved_reason
        if loaded or self._saved_current is not None:
            log.info("restored music queue (%d upcoming)", len(loaded))

    def _persist_queue(self) -> None:
        """Atomically replace the queue file. A crash mid-write must not wipe it."""
        path = self._queue_path
        if path is None:
            return
        payload = {
            "current": self.current.to_dict() if self.current else None,
            "queue": [track.to_dict() for track in self.queue],
            "paused": self.paused,
            "paused_reason": self.paused_reason if self.paused else None,
        }
        tmp = path.with_suffix(".json.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(strip_lone_surrogates(payload), ensure_ascii=False).encode("utf-8")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("short write saving music queue")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except (OSError, UnicodeError):
            log.warning("could not save music queue to %s", path, exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    def recover_interrupted(self) -> None:
        """Put the song that was playing back at the front, unless it still is."""
        saved = self._saved_current
        self._saved_current = None
        if saved is None:
            return
        if self.current is not None and self.current.track_key == saved.track_key:
            return
        if self.queue and self.queue[0].track_key == saved.track_key:
            return
        self.queue.appendleft(saved)
        self._persist_queue()

    def arm_saved_queue(self) -> None:
        """Restore the saved list onto the queue without starting playback."""
        if self._queue_armed or self._resumed_saved_queue:
            return
        self._queue_armed = True
        if self._saved_paused and self.current is None:
            self.paused = True
            self.paused_reason = self._saved_pause_reason or "user"
        self.recover_interrupted()

    async def play_armed_queue(self) -> Track | None:
        if self._resumed_saved_queue:
            return None
        if not self._queue_armed:
            self.arm_saved_queue()
        self._resumed_saved_queue = True
        if self.current is not None or not self.queue or self.paused:
            return None
        return await self.play_next()

    def note_playback_cleared(self) -> None:
        self.current = None
        self.paused = False
        self.paused_reason = None
        self._persist_queue()

    async def resume_saved_queue(self) -> Track | None:
        """Play the saved list when media is not already playing something.

        A second hello must not start a list we already decided to leave paused.
        """
        self.arm_saved_queue()
        return await self.play_armed_queue()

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

    def _schedule_youtube_save(self, video_id: str, track: Track) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _save() -> None:
            await download_youtube_to_library(
                video_id,
                self.library.music_dir,
                db=self.db,
                title=track.title,
                artist=track.artist,
                duration=track.duration_sec,
            )

        task = loop.create_task(_save(), name=f"yt-save-{video_id}")
        self._bg_save_tasks.add(task)
        task.add_done_callback(self._bg_save_tasks.discard)

    def _apply_yt_saved_cache(self, track: Track | None) -> Track | None:
        if track is None or track.platform != "youtube" or not track.track_key.startswith("youtube:"):
            return track
        vid = track.track_key.split(":", 1)[1].strip()
        if not _YT_ID_RE.match(vid):
            return track
        saved_row = self.db.get_yt_saved(vid)
        if saved_row and saved_row.get("path"):
            resolved_local = self.library.safe_resolve(str(saved_row["path"]))
            if resolved_local is not None:
                return Track(
                    track_key=track.track_key,
                    platform="local",
                    source=str(resolved_local),
                    title=track.title or str(saved_row.get("title") or vid),
                    artist=track.artist or str(saved_row.get("artist") or ""),
                    album=track.album,
                    genre=track.genre,
                    duration_sec=track.duration_sec or float(saved_row.get("duration") or 0.0),
                    requested_by=track.requested_by,
                )
        if self._get_settings().music.save_youtube_to_library:
            self._schedule_youtube_save(vid, track)
        return track

    async def save_youtube_track(self, track_or_id: Track | str) -> Path | None:
        if isinstance(track_or_id, Track):
            if not track_or_id.track_key.startswith("youtube:"):
                return None
            vid = track_or_id.track_key.split(":", 1)[1].strip()
            return await download_youtube_to_library(
                vid,
                self.library.music_dir,
                db=self.db,
                title=track_or_id.title,
                artist=track_or_id.artist,
                duration=track_or_id.duration_sec,
            )
        raw = track_or_id.strip()
        if _YT_ID_RE.match(raw):
            return await download_youtube_to_library(raw, self.library.music_dir, db=self.db)
        resolved = await resolve_youtube(raw)
        if resolved is None or not resolved.track_key.startswith("youtube:"):
            return None
        vid = resolved.track_key.split(":", 1)[1].strip()
        return await download_youtube_to_library(
            vid,
            self.library.music_dir,
            db=self.db,
            title=resolved.title,
            artist=resolved.artist,
            duration=resolved.duration_sec,
        )

    def _effective_tidal_tokens(self, tidal_token: str = "", tidal_refresh_token: str = "") -> tuple[str, str]:
        tok = tidal_token
        rtok = tidal_refresh_token
        if self._get_secrets is not None:
            sec = self._get_secrets()
            if not tok:
                tok = str(getattr(sec, "tidal_token", "") or "")
            if not rtok:
                rtok = str(getattr(sec, "tidal_refresh_token", "") or "")
        return tok, rtok

    async def resolve_tracks(
        self,
        query: str,
        *,
        requested_by: str = "",
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        spotify_client_id: str = "",
        spotify_client_secret: str = "",
        limit: int = 25,
    ) -> list[Track]:
        """Resolve a track, collection (Tidal/Spotify album/playlist/mix), or search query."""
        cleaned = normalize_x_twitter_url(unwrap_chat_url(query))
        if not cleaned:
            return []
        music_cfg = self._get_settings().music
        t_tok, t_rtok = self._effective_tidal_tokens(tidal_token, tidal_refresh_token)
        t_ref = parse_tidal_ref(cleaned)
        if t_ref is not None:
            if t_ref[0] in ("album", "playlist", "mix"):
                if isinstance(self.tidal, TidalSessionManager):
                    return await resolve_tidal_collection(
                        cleaned,
                        requested_by=requested_by,
                        tidal_token=t_tok,
                        tidal_refresh_token=t_rtok,
                        tidal_quality=music_cfg.tidal_quality,
                        tidal_manager=self.tidal,
                        limit=limit,
                    )
                if hasattr(self.tidal, "resolve_collection"):
                    return list(
                        await self.tidal.resolve_collection(cleaned, requested_by=requested_by, limit=limit)
                    )
                return []
            if isinstance(self.tidal, TidalSessionManager):
                tr = await self.resolve_query(
                    cleaned,
                    requested_by=requested_by,
                    tidal_token=t_tok,
                    tidal_refresh_token=t_rtok,
                    spotify_client_id=spotify_client_id,
                    spotify_client_secret=spotify_client_secret,
                )
            elif hasattr(self.tidal, "resolve_track"):
                tr = await self.tidal.resolve_track(cleaned, requested_by=requested_by)
            else:
                tr = None
            return [tr] if tr is not None else []
        host, path = _url_host_and_path(cleaned)
        if host in _SPOTIFY_HOSTS and (path.startswith("/album/") or path.startswith("/playlist/")):
            return await resolve_spotify_collection(
                cleaned,
                requested_by=requested_by,
                spotify_client_id=spotify_client_id,
                spotify_client_secret=spotify_client_secret,
                library=self.library,
                limit=limit,
            )
        tr = await self.resolve_query(
            cleaned,
            requested_by=requested_by,
            tidal_token=t_tok,
            tidal_refresh_token=t_rtok,
            spotify_client_id=spotify_client_id,
            spotify_client_secret=spotify_client_secret,
        )
        return [tr] if tr is not None else []

    async def resolve_query(
        self,
        query: str,
        *,
        requested_by: str = "",
        tidal_token: str = "",
        tidal_refresh_token: str = "",
        spotify_client_id: str = "",
        spotify_client_secret: str = "",
    ) -> Track | None:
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
                    bpm=exact.bpm,
                    musical_key=exact.musical_key,
                )
        music_cfg = self._get_settings().music
        t_tok, t_rtok = self._effective_tidal_tokens(tidal_token, tidal_refresh_token)
        if q.lower().startswith("tidal:"):
            t_ref = parse_tidal_ref(q)
            if t_ref and t_ref[0] == "track" and t_ref[1].isdigit():
                return await self.tidal.resolve_track(
                    int(t_ref[1]),
                    requested_by=requested_by,
                    tidal_token=t_tok,
                    tidal_refresh_token=t_rtok,
                    quality=music_cfg.tidal_quality,
                )
            if t_ref and t_ref[0] in ("album", "playlist", "mix"):
                return None
            tid = _extract_tidal_track_id(q)
            if tid is not None:
                return await self.tidal.resolve_track(
                    tid,
                    requested_by=requested_by,
                    tidal_token=t_tok,
                    tidal_refresh_token=t_rtok,
                    quality=music_cfg.tidal_quality,
                )
            sub_q = q.split(":", 1)[1].strip()
            if not sub_q:
                return None
            hits = await self.tidal.search_tracks(
                sub_q,
                requested_by=requested_by,
                tidal_token=t_tok,
                tidal_refresh_token=t_rtok,
                quality=music_cfg.tidal_quality,
                limit=1,
            )
            if hits:
                return hits[0]
            q = sub_q
        host, _path = _url_host_and_path(q)
        if host in _SPOTIFY_HOSTS or host in _TIDAL_HOSTS:
            t = await resolve_spotify_or_tidal(
                q,
                requested_by=requested_by,
                tidal_token=t_tok,
                tidal_refresh_token=t_rtok,
                tidal_quality=music_cfg.tidal_quality,
                tidal_manager=self.tidal,
                spotify_client_id=spotify_client_id,
                spotify_client_secret=spotify_client_secret,
                library=self.library,
            )
            if t:
                return self._apply_yt_saved_cache(t)
            return None
        if host:
            if host in _YOUTUBE_HOSTS or _is_x_twitter_host(host) or _is_bandcamp_host(host):
                return self._apply_yt_saved_cache(await resolve_youtube(q, requested_by=requested_by))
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
                    bpm=local_t.bpm,
                    musical_key=local_t.musical_key,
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
                bpm=t.bpm,
                musical_key=t.musical_key,
            )
        return self._apply_yt_saved_cache(await resolve_youtube(q, requested_by=requested_by))

    async def enqueue(
        self,
        track: Track,
        *,
        play_now: bool = False,
        play_next: bool = False,
        persist: bool = True,
    ) -> tuple[bool, str]:
        if self.db.is_blacklisted(track.track_key):
            return False, f"Track `{track.title}` is blacklisted."
        ok_genre, genre_msg = self.check_genre_allowed(track)
        if not ok_genre:
            return False, genre_msg
        if play_now or self.current is None:
            # The user picked what plays. Do not let a saved song jump ahead of it.
            self._saved_current = None
            if play_now and self.current is not None:
                self.queue.appendleft(track)
                await self.play_next(force_skip=True)
            else:
                await self._start_track(track, had_previous=False)
            if persist:
                self._persist_queue()
            return True, f"Now playing: **{track.title}**" + (f" — {track.artist}" if track.artist else "")
        if play_next:
            self.queue.appendleft(track)
            if persist:
                self._persist_queue()
            await self._notify_change()
            return True, f"Queued next (#1): **{track.title}**"
        self.queue.append(track)
        if persist:
            self._persist_queue()
        await self._notify_change()
        return True, f"Queued (#{len(self.queue)}): **{track.title}**"

    async def _start_track(self, track: Track, *, had_previous: bool = False, record_prev: bool = True) -> bool:
        if record_prev and self.current is not None and self.current.track_key != track.track_key:
            self._prev_stack.append(self.current)
        self._skip_voters.clear()
        music_cfg = self._get_settings().music
        audio_filter = "loudnorm=I=-16:TP=-1.5:LRA=11" if music_cfg.loudnorm else None
        crossfade = music_cfg.crossfade_ms if had_previous else 0
        play_source = track.source
        tid = _extract_tidal_track_id(track.track_key)
        if tid is not None:
            t_tok, t_rtok = self._effective_tidal_tokens()
            if hasattr(self.tidal, "resolve_stream_url"):
                fresh_url = await self.tidal.resolve_stream_url(
                    tid,
                    tidal_token=t_tok,
                    tidal_refresh_token=t_rtok,
                    quality=music_cfg.tidal_quality,
                )
            elif hasattr(self.tidal, "resolve_playback_url"):
                fresh_url = await self.tidal.resolve_playback_url(track)
            else:
                fresh_url = None
            if fresh_url:
                play_source = fresh_url
            elif track.title:
                fallback_tr = await _resolve_title_artist_local_or_yt(
                    track.title,
                    track.artist,
                    requested_by=track.requested_by,
                    library=self.library,
                )
                if fallback_tr is not None:
                    fallback_tr = self._apply_yt_saved_cache(fallback_tr) or fallback_tr
                    if fallback_tr.platform in ("local", "youtube", "stream"):
                        play_source = fallback_tr.source
        src_host, _ = _url_host_and_path(play_source)
        if src_host in _TIDAL_HOSTS:
            log.warning("Skipping unresolvable Tidal track %s (no playable stream URL)", track.track_key)
            self.current = None
            self.paused = False
            self.paused_reason = None
            await self._notify_change()
            return False
        self.current = track
        self.paused = False
        self.paused_reason = None
        await self.ipc.set_volume(self.volume)
        await self.ipc.play(
            track.track_key,
            play_source,
            audio_filter=audio_filter,
            crossfade_ms=crossfade,
        )
        self.db.record_play(track.track_key, track.title, track.artist, track.album, track.platform)
        await self._notify_change()
        return True

    async def play_next(self, *, force_skip: bool = False) -> Track | None:
        outgoing = self.current
        had_prev = outgoing is not None
        if (
            outgoing is not None
            and not force_skip
            and self.mode == "loop"
            and not self.db.is_blacklisted(outgoing.track_key)
            and self.check_genre_allowed(outgoing)[0]
        ):
            started = await self._start_track(outgoing, had_previous=True, record_prev=False)
            if started:
                self._persist_queue()
                return outgoing
            # If loop track failed to start, fall through to queue
        if outgoing is not None and self.mode == "rloop" and not self.db.is_blacklisted(outgoing.track_key):
            self.queue.append(outgoing)

        def drop(track: Track) -> None:
            self.queue = deque(item for item in self.queue if item is not track)

        while self.queue:
            pick = 0
            if self.mode in ("random", "rloop") and len(self.queue) > 1:
                pick = random.randrange(len(self.queue))
            nxt = self.queue[pick]
            if self.db.is_blacklisted(nxt.track_key):
                drop(nxt)
                continue
            ok_genre, _ = self.check_genre_allowed(nxt)
            if not ok_genre:
                drop(nxt)
                continue
            # Still queued while the stream resolves. A failed start drops only this track.
            started = await self._start_track(nxt, had_previous=had_prev)
            drop(nxt)
            if started:
                self._persist_queue()
                return nxt
        self.current = None
        self.paused = False
        self.paused_reason = None
        self._skip_voters.clear()
        self._persist_queue()
        await self.ipc.stop_playback()
        await self._notify_change()
        for cb in self._on_idle_callbacks:
            res = cb()
            if asyncio.iscoroutine(res):
                await res
        return None

    def set_mode(self, mode: str) -> bool:
        m = mode.strip().lower()
        if m not in _VALID_MODES:
            return False
        self.mode = m
        return True

    def clear_queue(self) -> int:
        count = len(self.queue)
        self.queue.clear()
        self._saved_current = None
        self._saved_paused = False
        self._saved_pause_reason = None
        self._persist_queue()
        return count

    def remove_from_queue(self, pos_1based: int) -> Track | None:
        if pos_1based < 1 or pos_1based > len(self.queue):
            return None
        items = list(self.queue)
        removed = items.pop(pos_1based - 1)
        self.queue = deque(items)
        self._persist_queue()
        return removed

    async def jump_to(self, pos_1based: int) -> Track | None:
        if pos_1based < 1 or pos_1based > len(self.queue):
            return None
        items = list(self.queue)
        target = items[pos_1based - 1]
        self.queue = deque(items[pos_1based:])
        await self._start_track(target, had_previous=self.current is not None)
        self._persist_queue()
        return target

    async def play_previous(self) -> Track | None:
        if not self._prev_stack:
            return None
        prev = self._prev_stack.pop()
        if self.current is not None:
            self.queue.appendleft(self.current)
        await self._start_track(prev, had_previous=self.current is not None, record_prev=False)
        self._persist_queue()
        return prev

    def register_skip_vote(self, voter_uid: str, eligible_humans: int) -> tuple[bool, int, int]:
        needed = max(1, (max(1, eligible_humans) // 2) + 1)
        uid = voter_uid.strip() or "anon"
        self._skip_voters.add(uid)
        votes = len(self._skip_voters)
        return votes >= needed, votes, needed

    async def toggle_karaoke(self) -> bool:
        self._karaoke_active = not self._karaoke_active
        await self.ipc.set_duck(self._karaoke_active, 35.0 if self._karaoke_active else 100.0)
        await self._notify_change()
        return self._karaoke_active

    async def handle_track_ended(self, track_id: str) -> None:
        if self.current and self.current.track_key == track_id:
            await self.play_next(force_skip=False)

    async def stop(self) -> None:
        self.queue.clear()
        self.current = None
        self.paused = False
        self.paused_reason = None
        self._saved_current = None
        self._saved_paused = False
        self._saved_pause_reason = None
        self._skip_voters.clear()
        self._persist_queue()
        await self.ipc.stop_playback()
        await self._notify_change()

    async def pause(self, *, reason: str = "user") -> bool:
        if self.current is None:
            return False
        self.paused = True
        self.paused_reason = "alone" if reason == "alone" else "user"
        self._persist_queue()
        await self.ipc.pause()
        await self._notify_change()
        return True

    async def resume(self) -> bool:
        if self.current is None:
            if self.paused and self.queue:
                self.paused = False
                self.paused_reason = None
                played = await self.play_next()
                return played is not None
            return False
        self.paused = False
        self.paused_reason = None
        self._persist_queue()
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
