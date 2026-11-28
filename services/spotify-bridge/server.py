#!/usr/bin/env python3
"""
Moneypenny Spotify bridge (librespot-compatible contract).

Implements the bot StreamProvider bridge shape (DESIGN §7.3 / R-R6):

  GET /health
  GET /resolve?uri=<spotify-track-uri-or-url>
      → { streamUrl, title?, artist?, durationSec?, coverUrl? }
  GET /playlist?uri=<spotify-playlist-uri-or-url>
      → { tracks: [{ uri, title, artist, durationSec?, coverUrl? }] }

Audio path:
  - When LIBRESPOT_HTTP_BASE is set (e.g. go-librespot / spotifyd HTTP plugin
    exposing per-track streams), /resolve returns that stream URL.
  - Without a live librespot process, /resolve and /playlist return clear
    503 unavailable — the bot fails open (metadata→search or skip).

Premium Spotify account required for real audio. This sidecar never embeds
GPL code; it only speaks HTTP to operator-supplied librespot.

Env:
  PORT                 default 8082
  LIBRESPOT_HTTP_BASE  optional base for track audio, e.g. http://librespot:24879
  SPOTIFY_CLIENT_ID    optional Web API for metadata/playlist expansion
  SPOTIFY_CLIENT_SECRET
  SPOTIFY_REFRESH_TOKEN  or SPOTIFY_ACCESS_TOKEN
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8082"))
LIBRESPOT = os.environ.get("LIBRESPOT_HTTP_BASE", "").rstrip("/")
CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
ACCESS_TOKEN = os.environ.get("SPOTIFY_ACCESS_TOKEN", "").strip()
REFRESH_TOKEN = os.environ.get("SPOTIFY_REFRESH_TOKEN", "").strip()
_TOKEN_LOCK = threading.Lock()
_TOKEN_STATE: dict[str, object] = {
    "access_token": ACCESS_TOKEN,
    "expires_at": 0.0,
}

_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


def _json(handler: BaseHTTPRequestHandler, code: int, obj: dict) -> None:
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _clean_spotify_id(candidate: str) -> str | None:
    if not candidate.isascii() or not candidate.isalnum() or not _SPOTIFY_ID_RE.fullmatch(candidate):
        return None
    return candidate


def track_id(ref: str) -> str | None:
    ref = ref.strip()
    m = re.search(r"spotify:track:([A-Za-z0-9]+)", ref)
    if m:
        return _clean_spotify_id(m.group(1))
    m = re.search(r"open\.spotify\.com/(?:intl-[a-z-]+/)?track/([A-Za-z0-9]+)", ref, re.I)
    if m:
        return _clean_spotify_id(m.group(1))
    return None


def playlist_id(ref: str) -> str | None:
    ref = ref.strip()
    m = re.search(r"spotify:playlist:([A-Za-z0-9]+)", ref)
    if m:
        return _clean_spotify_id(m.group(1))
    m = re.search(r"open\.spotify\.com/(?:intl-[a-z-]+/)?playlist/([A-Za-z0-9]+)", ref, re.I)
    if m:
        return _clean_spotify_id(m.group(1))
    return None


def _api_token(force_refresh: bool = False) -> str | None:
    with _TOKEN_LOCK:
        now = time.time()
        token = str(_TOKEN_STATE["access_token"] or "")
        expires_at = float(_TOKEN_STATE["expires_at"] or 0.0)
        can_refresh = bool(CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN)
        if token and not force_refresh:
            if not can_refresh or expires_at == 0.0 or now < expires_at:
                return token
        if not can_refresh:
            return token or None
        data = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": REFRESH_TOKEN,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            }
        ).encode()
        req = urllib.request.Request(
            "https://accounts.spotify.com/api/token",
            data=data,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode())
                new_token = str(payload.get("access_token") or "")
                ttl = int(payload.get("expires_in") or 3600)
                _TOKEN_STATE["access_token"] = new_token
                _TOKEN_STATE["expires_at"] = time.time() + max(60, ttl - 60)
                return new_token or None
        except Exception as e:
            print(f"[spotify-bridge] token refresh failed: {e}", flush=True)
            if force_refresh:
                _TOKEN_STATE["access_token"] = ""
                _TOKEN_STATE["expires_at"] = 0.0
            return None


def _build_spotify_api_url(path_or_url: str) -> str | None:
    raw = (
        path_or_url
        if path_or_url.startswith("https://api.spotify.com/")
        else f"https://api.spotify.com/v1{path_or_url}"
    )
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme != "https" or parts.netloc != "api.spotify.com":
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) == 3 and segs[0] == "v1" and segs[1] == "tracks":
        clean_id = _clean_spotify_id(segs[2])
        if not clean_id:
            return None
        safe_path = "/v1/tracks/" + urllib.parse.quote(clean_id, safe="")
    elif len(segs) == 4 and segs[0] == "v1" and segs[1] == "playlists" and segs[3] == "tracks":
        clean_id = _clean_spotify_id(segs[2])
        if not clean_id:
            return None
        safe_path = "/v1/playlists/" + urllib.parse.quote(clean_id, safe="") + "/tracks"
    else:
        return None
    safe_params: list[tuple[str, str]] = []
    for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
        if k in ("offset", "limit"):
            try:
                safe_params.append((k, str(max(0, int(v)))))
            except ValueError:
                return None
        elif k == "market" and re.fullmatch(r"[A-Za-z]{2}", v):
            safe_params.append(("market", urllib.parse.quote(v.upper(), safe="")))
    safe_query = urllib.parse.urlencode(safe_params)
    return urllib.parse.urlunsplit(("https", "api.spotify.com", safe_path, safe_query, ""))


def _api_get(path_or_url: str, _retried: bool = False) -> dict | None:
    tok = _api_token(force_refresh=_retried)
    if not tok:
        return None
    url = _build_spotify_api_url(path_or_url)
    if not url:
        return None
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {tok}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 401 and not _retried and CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN:
            return _api_get(path_or_url, _retried=True)
        print(f"[spotify-bridge] API {path_or_url} failed: {e}", flush=True)
        return None
    except Exception as e:
        print(f"[spotify-bridge] API {path_or_url} failed: {e}", flush=True)
        return None


def librespot_stream_url(tid: str) -> str | None:
    if not LIBRESPOT:
        return None
    clean = _clean_spotify_id(tid)
    if not clean:
        return None
    # Common go-librespot / custom HTTP plugin patterns
    candidates = [
        f"{LIBRESPOT}/track/{clean}",
        f"{LIBRESPOT}/stream/{clean}",
        f"{LIBRESPOT}/audio/{clean}",
    ]
    for url in candidates:
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if 200 <= resp.status < 400:
                    return url
        except Exception:
            continue
    # Prefer first candidate even if HEAD fails — ffmpeg will probe
    return candidates[0]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[spotify-bridge] {self.address_string()} {fmt % args}", flush=True)

    def do_GET(self) -> None:
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/health":
            # webApi usable when we have client + refresh/access; secret alone insufficient
            with _TOKEN_LOCK:
                has_token = bool(_TOKEN_STATE["access_token"])
            web_ready = bool(
                has_token
                or (CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN)
            )
            _json(
                self,
                200,
                {
                    "ok": True,
                    "engine": "spotify-bridge",
                    # Clear split: metadata/playlist vs real audio
                    "librespot": bool(LIBRESPOT),
                    "audioAvailable": bool(LIBRESPOT),
                    "webApi": web_ready,
                    "playlistExpandAvailable": web_ready,
                    "metadataAvailable": web_ready,
                    "note": (
                        "Set LIBRESPOT_HTTP_BASE for audio /resolve; "
                        "SPOTIFY_CLIENT_ID/SECRET + refresh token for /playlist metadata. "
                        "Without librespot, /resolve returns 503 (bot fails open)."
                    ),
                },
            )
            return

        if u.path == "/resolve":
            ref = (q.get("uri") or [""])[0]
            tid = track_id(ref)
            if not tid:
                _json(self, 400, {"error": f"no Spotify track id in '{ref}'"})
                return
            stream = librespot_stream_url(tid)
            meta = _api_get(f"/tracks/{tid}") or {}
            if not stream:
                _json(
                    self,
                    503,
                    {
                        "error": "librespot unavailable — set LIBRESPOT_HTTP_BASE or run go-librespot",
                        "title": meta.get("name"),
                        "artist": (meta.get("artists") or [{}])[0].get("name"),
                    },
                )
                return
            artists = meta.get("artists") or []
            _json(
                self,
                200,
                {
                    "streamUrl": stream,
                    "title": meta.get("name") or f"Spotify {tid}",
                    "artist": artists[0].get("name") if artists else "Spotify",
                    "durationSec": int((meta.get("duration_ms") or 0) / 1000) or None,
                    "coverUrl": ((meta.get("album") or {}).get("images") or [{}])[0].get("url"),
                },
            )
            return

        if u.path == "/playlist":
            ref = (q.get("uri") or [""])[0]
            pid = playlist_id(ref)
            if not pid:
                _json(self, 400, {"error": f"no Spotify playlist id in '{ref}'"})
                return
            next_path: str | None = f"/playlists/{pid}/tracks?limit=100"
            tracks = []
            pages = 0
            while next_path and pages < 5:
                data = _api_get(next_path)
                if data is None:
                    if pages == 0:
                        _json(
                            self,
                            503,
                            {
                                "error": "Spotify Web API unavailable — set SPOTIFY_CLIENT_ID/SECRET + refresh token",
                                "tracks": [],
                            },
                        )
                        return
                    break
                pages += 1
                for item in data.get("items") or []:
                    t = item.get("track") or {}
                    if not t.get("id"):
                        continue
                    arts = t.get("artists") or []
                    tracks.append(
                        {
                            "uri": t.get("uri") or f"spotify:track:{t['id']}",
                            "title": t.get("name"),
                            "artist": arts[0].get("name") if arts else "Spotify",
                            "durationSec": int((t.get("duration_ms") or 0) / 1000) or None,
                            "coverUrl": ((t.get("album") or {}).get("images") or [{}])[0].get("url"),
                        }
                    )
                nxt = data.get("next")
                next_path = nxt if isinstance(nxt, str) and nxt.startswith("https://api.spotify.com/") else None
            _json(self, 200, {"tracks": tracks})
            return

        _json(self, 404, {"error": "not found"})


def main() -> None:
    print(
        f"[spotify-bridge] :{PORT} librespot={bool(LIBRESPOT)} webApi={bool(CLIENT_ID)}",
        flush=True,
    )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
