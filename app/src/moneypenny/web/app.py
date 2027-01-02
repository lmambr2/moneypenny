"""FastAPI Operator Console with Jinja2 + vendored HTMX/SSE + Alpine.js.

Security guarantees:
- Argon2id authentication (with transparent bcrypt upgrade from v1)
- Signed HttpOnly SameSite=Lax session cookies
- Mandatory CSRF validation on every mutating request
- Exact Web<->TS nickname rank linking (never substring)
- All playback/bot commands execute through `CommandRouter` + `RightsEvaluator`
- Secrets are never serialized into HTML or JSON responses
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import html
import json
import logging
import os
import re
import shutil
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from moneypenny import __version__
from moneypenny.config import (
    BUILTIN_PROFILES,
    AppSettings,
    RightsRule,
    classify_active_profiles,
    npu_hub_url_allowed,
)
from moneypenny.control import ALIASES, LLM_PROPOSABLE_COMMANDS, BrainDisposer, CommandResult
from moneypenny.economy import ORE_CATALOG, REFINERY_METHODS, calculate_refinery, sync_ship_list_to_db
from moneypenny.ingest_schemas import IngestReviewDecision
from moneypenny.mcp_server import build_mcp_router
from moneypenny.music import fetch_lyrics, search_youtube_tracks
from moneypenny.ocr_ingest import (
    ALLOWED_EXTENSIONS,
    MAX_BATCH_BYTES,
    MAX_BATCH_FILES,
    MAX_SCREENSHOT_BYTES,
    _has_valid_image_magic,
    apply_ingest_review,
    create_ingest_router,
)
from moneypenny.rag import export_markdown_document
from moneypenny.rights import Identity, Role, link_web_user_to_ts_groups
from moneypenny.runtime import AppRuntime

log = logging.getLogger(__name__)
_WEB_DIR = Path(__file__).parent
_TEMPLATES = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
SESSION_COOKIE = "mp_session"

_UPLOAD_AUDIO_EXTS: tuple[str, ...] = (".mp3", ".flac", ".ogg", ".opus", ".wav", ".m4a")
_UPLOAD_IMG_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_MAX_AUDIO_UPLOAD_BYTES = 100 * 1024 * 1024
_MAX_DOC_UPLOAD_BYTES = 2 * 1024 * 1024
_MAX_IMG_UPLOAD_BYTES = 16 * 1024 * 1024
_MIX_FRAME_BYTES = 960 * 2 * 2  # 20 ms @ 48 kHz stereo s16le


def _sanitize_upload_stem(raw_filename: str | None, fallback: str = "upload") -> tuple[str, str]:
    base = Path(raw_filename or "").name
    ext = Path(base).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(base).stem).strip("_")[:80]
    return (stem or fallback), ext


def _streaming_wav_header(sample_rate: int = 48_000, channels: int = 2, bits_per_sample: int = 16) -> bytes:
    """Build a 44-byte streaming RIFF/WAVE PCM header with max length (`0x7FFFFFFF`)."""
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    data_len = 0x7FFF_FFFF
    riff_len = 0x7FFF_FFFF
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_len,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_len,
    )


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_user_aliases_text(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in raw.splitlines():
        s = line.strip()
        if not s or "=" not in s:
            continue
        phrase, target = s.split("=", 1)
        p_clean = " ".join(phrase.strip().lower().split())
        t_clean = target.strip()
        if p_clean and t_clean:
            if not t_clean.startswith("!"):
                t_clean = f"!{t_clean}"
            out[p_clean] = t_clean
    return out


_VALID_OVERRIDE_ROLES = ("guest", "member", "dj", "analyst", "admin")


def _parse_command_overrides_text(raw: str) -> dict[str, RightsRule]:
    """Parse `command = min_role [| sgid1, sgid2] [| uid1, uid2]` (or `:` separator) lines safely."""
    out: dict[str, RightsRule] = {}
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        sep = "=" if "=" in s else (":" if ":" in s else "")
        if not sep:
            continue
        cmd_raw, rhs = s.split(sep, 1)
        cmd_clean = cmd_raw.strip().lower().lstrip("!")
        cmd = ALIASES.get(cmd_clean, cmd_clean)
        if not cmd:
            continue
        parts = [p.strip() for p in rhs.split("|")]
        role_tok = parts[0].lower() if parts and parts[0] else "admin"
        min_role = role_tok if role_tok in _VALID_OVERRIDE_ROLES else "admin"
        sgids = _split_csv(parts[1]) if len(parts) >= 2 else []
        uids = _split_csv(parts[2]) if len(parts) >= 3 else []
        out[cmd] = RightsRule(
            min_role=min_role,  # type: ignore[arg-type]
            allowed_server_groups=sgids,
            allowed_uids=uids,
        )
    return out


def _format_command_overrides_text(overrides: dict[str, RightsRule]) -> str:
    lines: list[str] = []
    for cmd in sorted(overrides.keys()):
        rule = overrides[cmd]
        parts = [rule.min_role]
        if rule.allowed_server_groups or rule.allowed_uids:
            parts.append(", ".join(rule.allowed_server_groups))
        if rule.allowed_uids:
            parts.append(", ".join(rule.allowed_uids))
        lines.append(f"{cmd} = {' | '.join(parts)}")
    return "\n".join(lines)


class _DryRunDisposer(BrainDisposer):
    """Recording disposer for AI Harness dry-run mode (never invokes router.dispatch)."""

    def __init__(self, base: BrainDisposer) -> None:
        super().__init__(base.router, allowed_commands=base._allowed_commands, max_calls=base.max_calls)
        self.recorded: list[dict[str, str]] = []

    async def dispose_tool_call(self, tool_name: str, raw_args: str, identity: Identity) -> CommandResult:
        import shlex

        canonical = ALIASES.get(tool_name.strip().lower(), tool_name.strip().lower())
        if canonical not in LLM_PROPOSABLE_COMMANDS:
            msg = f"Dry-run rejected: `{canonical}` is not LLM-proposable."
            self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "rejected", "reason": msg})
            return CommandResult(ok=False, reply=msg)
        if self._allowed_commands is not None and canonical not in self.effective_commands:
            msg = f"Dry-run rejected: `{canonical}` is not permitted by active skill."
            self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "rejected", "reason": msg})
            return CommandResult(ok=False, reply=msg)
        try:
            args = shlex.split(raw_args) if raw_args.strip() else []
        except ValueError:
            args = raw_args.split()
        if canonical == "doctrine" and args and args[0].lower() == "reindex":
            msg = "Dry-run rejected: `doctrine reindex` requires direct operator command."
            self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "rejected", "reason": msg})
            return CommandResult(ok=False, reply=msg)
        if canonical == "tidal" and args and args[0].lower() in ("login", "logout"):
            msg = "Dry-run rejected: `tidal login/logout` requires direct operator command."
            self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "rejected", "reason": msg})
            return CommandResult(ok=False, reply=msg)
        allowed, reason = self.router.rights.check_command(canonical, identity)
        if not allowed:
            self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "denied", "reason": reason})
            return CommandResult(ok=False, reply=reason)
        msg = f"[DRY-RUN] Would execute `!{canonical} {raw_args.strip()}`."
        self.recorded.append({"command": canonical, "args": raw_args.strip(), "status": "allowed", "reason": msg})
        return CommandResult(ok=True, reply=msg)


def create_app(runtime: AppRuntime, *, manage_lifecycle: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if manage_lifecycle:
            await runtime.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await runtime.stop()

    app = FastAPI(title="Moneypenny v2 Console", version=__version__, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "media-src 'self' blob:; "
            "connect-src 'self'"
        )
        return response

    # Mount MCP JSON-RPC endpoint
    app.include_router(build_mcp_router(lambda: runtime.settings, runtime.secrets, runtime.router))

    # ── Auth & CSRF Helpers ──────────────────────────────────────────────────

    def _current_session(request: Request) -> dict[str, Any] | None:
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            return None
        return runtime.db.get_session(sid)

    def _require_user(request: Request) -> dict[str, Any]:
        if runtime.db.count_users() == 0:
            raise HTTPException(status_code=307, headers={"Location": "/setup"})
        sess = _current_session(request)
        if not sess:
            raise HTTPException(status_code=307, headers={"Location": "/login"})
        return sess

    async def _require_csrf(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
        token = request.headers.get("X-CSRF-Token", "").strip()
        if not token:
            form = await request.form()
            token = str(form.get("csrf_token") or "").strip()
        expected = str(sess.get("csrf_token") or "")
        if not token or not expected or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=403, detail="CSRF token invalid or missing")
        return sess

    async def _require_admin_csrf(sess: dict[str, Any] = Depends(_require_csrf)) -> dict[str, Any]:
        if Role.parse(str(sess.get("role", ""))) < Role.ADMIN:
            raise HTTPException(status_code=403, detail="Admin role required")
        return sess

    async def _web_identity(sess: dict[str, Any]) -> Identity:
        ts_clients = await runtime.ipc.list_clients() if runtime.ipc.connected else []
        groups = link_web_user_to_ts_groups(sess.get("ts_nickname"), ts_clients)
        return Identity(
            source="web",
            uid=str(sess["user_id"]),
            name=str(sess["username"]),
            server_groups=groups,
            web_role=Role.parse(str(sess.get("role", "member"))),
        )

    def _ctx(request: Request, sess: dict[str, Any] | None, active: str, **extra: Any) -> dict[str, Any]:
        return {
            "request": request,
            "user": sess,
            "csrf_token": sess["csrf_token"] if sess else "",
            "active_nav": active,
            "version": __version__,
            "ipc_connected": runtime.ipc.connected,
            "ts_connected": runtime.ipc.ts_connected,
            **extra,
        }

    # ── Health Probe & Live Browser Audio Stream (`S7`, `E5`) ────────────────

    @app.get("/api/health")
    async def api_health() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "ipc_connected": runtime.ipc.connected,
                "ts_connected": runtime.ipc.ts_connected,
                "native": runtime.ipc.native_opus,
                "voice_mode": runtime.settings.voice.mode,
                "llm_model": runtime.settings.llm.primary_model,
                "skills_loaded": runtime.skills.count,
            }
        )

    @app.get("/api/audio/stream")
    async def api_audio_stream(
        request: Request,
        fmt: str = "auto",
        max_frames: int = 0,
        _sess: dict[str, Any] = Depends(_require_user),
    ) -> StreamingResponse:
        """Stream the live post-limiter 48 kHz stereo Mixer output (`FRAME_MIX_PCM`) to the browser."""
        use_ogg = fmt == "ogg" or (fmt == "auto" and shutil.which("ffmpeg") is not None)
        bounded = max(0, min(max_frames, 3000))
        silence = b"\x00" * _MIX_FRAME_BYTES

        if not use_ogg:
            async def wav_gen() -> AsyncIterator[bytes]:
                q = await runtime.ipc.subscribe_mix_pcm()
                sent = 0
                try:
                    yield _streaming_wav_header()
                    while True:
                        if bounded and sent >= bounded:
                            break
                        if await request.is_disconnected():
                            break
                        try:
                            pcm = await asyncio.wait_for(q.get(), timeout=0.04)
                        except TimeoutError:
                            pcm = silence
                        yield pcm
                        sent += 1
                finally:
                    await runtime.ipc.unsubscribe_mix_pcm(q)

            return StreamingResponse(
                wav_gen(),
                media_type="audio/wav",
                headers={"Cache-Control": "no-store"},
            )

        async def ogg_gen() -> AsyncIterator[bytes]:
            q = await runtime.ipc.subscribe_mix_pcm()
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-i",
                "pipe:0",
                "-c:a",
                "libopus",
                "-b:a",
                "96k",
                "-vbr",
                "on",
                "-application",
                "audio",
                "-page_duration",
                "20000",
                "-f",
                "ogg",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )

            async def _pump_stdin() -> None:
                sent = 0
                try:
                    assert proc.stdin is not None
                    while True:
                        if bounded and sent >= bounded:
                            break
                        try:
                            pcm = await asyncio.wait_for(q.get(), timeout=0.04)
                        except TimeoutError:
                            pcm = silence
                        proc.stdin.write(pcm)
                        await proc.stdin.drain()
                        sent += 1
                except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
                    # Normal teardown when the browser disconnects or ffmpeg terminates
                    return
                finally:
                    if proc.stdin is not None:
                        with contextlib.suppress(Exception):
                            proc.stdin.close()

            feeder = asyncio.create_task(_pump_stdin(), name="audio-stream-stdin")
            try:
                assert proc.stdout is not None
                while True:
                    if await request.is_disconnected():
                        break
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        break
                    yield chunk
            finally:
                feeder.cancel()
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                await runtime.ipc.unsubscribe_mix_pcm(q)

        return StreamingResponse(
            ogg_gen(),
            media_type="audio/ogg",
            headers={"Cache-Control": "no-store"},
        )

    # ── First-Run Setup & Login / Logout ─────────────────────────────────────

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request) -> Response:
        if runtime.db.count_users() > 0:
            return RedirectResponse("/login", status_code=303)
        return _TEMPLATES.TemplateResponse(request, "setup.html", _ctx(request, None, "setup", error=""))

    @app.post("/setup", response_class=HTMLResponse)
    async def setup_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        ts_nickname: str = Form(""),
    ) -> Response:
        if runtime.db.count_users() > 0:
            raise HTTPException(status_code=403, detail="Initial setup already completed")
        if len(username.strip()) < 2 or len(password) < 8:
            return _TEMPLATES.TemplateResponse(
                request,
                "setup.html",
                _ctx(request, None, "setup", error="Username >= 2 chars and password >= 8 chars required."),
                status_code=400,
            )
        user = runtime.db.create_user(username.strip(), password, role="admin", ts_nickname=ts_nickname.strip() or None)
        sess = runtime.db.create_session(user["id"])
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(SESSION_COOKIE, sess["id"], httponly=True, samesite="lax")
        return resp

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        if runtime.db.count_users() == 0:
            return RedirectResponse("/setup", status_code=303)
        return _TEMPLATES.TemplateResponse(request, "login.html", _ctx(request, None, "login", error=""))

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)) -> Response:
        user = await asyncio.to_thread(runtime.db.authenticate_user, username, password)
        if not user:
            return _TEMPLATES.TemplateResponse(
                request,
                "login.html",
                _ctx(request, None, "login", error="Invalid username or password."),
                status_code=401,
            )
        sess = runtime.db.create_session(user["id"])
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(SESSION_COOKIE, sess["id"], httponly=True, samesite="lax")
        return resp

    @app.post("/logout")
    async def logout(request: Request, sess: dict[str, Any] = Depends(_require_csrf)) -> Response:
        runtime.db.delete_session(sess["session_id"])
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    # ── Console / Player + Live SSE ──────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def console_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        return _TEMPLATES.TemplateResponse(
            request,
            "console.html",
            _ctx(
                request,
                sess,
                "console",
                player=runtime.music.snapshot(),
                radio=runtime.radio.status(),
                activity=list(runtime.events.activity_log)[:25],
                history=runtime.db.recent_plays(12),
            ),
        )

    @app.get("/partials/player", response_class=HTMLResponse)
    async def partial_player(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        return _TEMPLATES.TemplateResponse(
            request,
            "partials/player_card.html",
            _ctx(request, sess, "console", player=runtime.music.snapshot()),
        )

    @app.get("/events")
    async def sse_events(request: Request, _sess: dict[str, Any] = Depends(_require_user)) -> StreamingResponse:
        q = runtime.events.subscribe()

        async def gen() -> AsyncIterator[str]:
            try:
                init_payload = json.dumps({"ipc": runtime.ipc.connected, "ts": runtime.ipc.ts_connected})
                yield f"event: status\ndata: {init_payload}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev_name, payload = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"event: {ev_name}\ndata: {json.dumps(payload)}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                runtime.events.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/actions/command", response_class=HTMLResponse)
    async def action_command(
        request: Request,
        command: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        line = command.strip()
        if not line.startswith("!"):
            line = f"!{line}"
        res = await runtime.router.dispatch_text(line, ident)
        if res is None:
            return HTMLResponse('<div class="flash error">Empty command.</div>', status_code=400)
        cls = "flash" if res.ok else "flash error"
        return HTMLResponse(f'<div class="{cls}">{html.escape(res.reply, quote=True)}</div>')

    @app.post("/actions/player/{action}", response_class=HTMLResponse)
    async def action_player(
        request: Request,
        action: str,
        value: str = Form(""),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        cmd_map = {
            "pause": "!pause",
            "resume": "!resume",
            "skip": "!skip",
            "stop": "!stop",
            "vol": f"!vol {value.strip()}",
            "play": f"!play {value.strip()}",
            "add": f"!add {value.strip()}",
        }
        cmd_line = cmd_map.get(action)
        if not cmd_line:
            raise HTTPException(status_code=400, detail="Unknown player action")
        res = await runtime.router.dispatch_text(cmd_line, ident)
        status_code = 200 if (res and res.ok) else 403
        return _TEMPLATES.TemplateResponse(
            request,
            "partials/player_card.html",
            _ctx(
                request,
                sess,
                "console",
                player=runtime.music.snapshot(),
                flash=res.reply if res else "",
                flash_err=not (res and res.ok),
            ),
            status_code=status_code,
        )

    # ── Library, Uploads & Playlists (`B8`, Track B4, Track B7) ──────────────

    @app.get("/library", response_class=HTMLResponse)
    async def library_page(request: Request, q: str = "", sess: dict[str, Any] = Depends(_require_user)) -> Response:
        tracks = runtime.library.search(q, limit=100)
        playlists = [
            {**pl, "tracks": runtime.db.get_playlist_tracks(int(pl["id"]))} for pl in runtime.db.list_playlists()
        ]
        tags_map = {str(r["track_key"]): r for r in runtime.db.list_all_track_tags()}
        return _TEMPLATES.TemplateResponse(
            request,
            "library.html",
            _ctx(
                request,
                sess,
                "library",
                query=q,
                tracks=tracks,
                track_tags=tags_map,
                yt_saved=runtime.db.list_yt_saved(25),
                playlists=playlists,
                blacklist=runtime.db.list_blacklist(),
            ),
        )

    @app.post("/actions/library/youtube-search", response_class=HTMLResponse)
    async def action_youtube_search(
        query: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("play", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        results = await search_youtube_tracks(query.strip(), limit=6)
        if not results:
            return HTMLResponse('<div class="flash">No YouTube results found.</div>')
        csrf_esc = html.escape(str(sess.get("csrf_token") or ""), quote=True)
        rows_html: list[str] = []
        for t in results:
            title_esc = html.escape(t.title, quote=True)
            artist_esc = html.escape(t.artist, quote=True)
            src_esc = html.escape(t.source, quote=True)
            vid_esc = html.escape(t.track_key.split(":", 1)[1] if ":" in t.track_key else t.track_key, quote=True)
            rows_html.append(
                f"<tr><td>{title_esc}</td><td class=\"muted\">{artist_esc}</td><td class=\"row\">"
                f'<form hx-post="/actions/command" hx-target="#lib-flash" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf_esc}">'
                f'<input type="hidden" name="command" value="!play {src_esc}">'
                f"<button type=\"submit\">Play</button></form>"
                f'<form hx-post="/actions/command" hx-target="#lib-flash" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf_esc}">'
                f'<input type="hidden" name="command" value="!add {src_esc}">'
                f"<button type=\"submit\">Queue</button></form>"
                f'<form hx-post="/actions/library/save-youtube" hx-target="#lib-flash" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf_esc}">'
                f'<input type="hidden" name="video_id" value="{vid_esc}">'
                f"<button type=\"submit\">Save</button></form>"
                f"</td></tr>"
            )
        return HTMLResponse(
            "<table><thead><tr><th>Title</th><th>Channel</th><th>Actions</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table>"
        )

    @app.post("/actions/library/tidal-search", response_class=HTMLResponse)
    async def action_tidal_search(
        query: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("tidal", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        results = await runtime.tidal.search_tracks(
            query.strip(),
            requested_by=ident.name,
            tidal_token=runtime.secrets.tidal_token,
            tidal_refresh_token=runtime.secrets.tidal_refresh_token,
            quality=runtime.settings.music.tidal_quality,
            limit=6,
        )
        if not results:
            return HTMLResponse('<div class="flash">No Tidal HiFi results found.</div>')
        csrf_esc = html.escape(str(sess.get("csrf_token") or ""), quote=True)
        rows_html: list[str] = []
        for t in results:
            title_esc = html.escape(t.title, quote=True)
            artist_esc = html.escape(t.artist, quote=True)
            album_esc = html.escape(t.album, quote=True)
            key_esc = html.escape(t.track_key, quote=True)
            rows_html.append(
                f'<tr><td>{title_esc}</td><td class="muted">{artist_esc}</td>'
                f'<td class="muted">{album_esc}</td><td class="row">'
                f'<form hx-post="/actions/command" hx-target="#lib-flash" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf_esc}">'
                f'<input type="hidden" name="command" value="!play {key_esc}">'
                f'<button type="submit">Play</button></form>'
                f'<form hx-post="/actions/command" hx-target="#lib-flash" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf_esc}">'
                f'<input type="hidden" name="command" value="!add {key_esc}">'
                f'<button type="submit">Queue</button></form>'
                f"</td></tr>"
            )
        return HTMLResponse(
            "<table><thead><tr><th>Title</th><th>Artist</th><th>Album</th><th>Actions</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table>"
        )

    @app.post("/actions/tidal/login", response_class=HTMLResponse)
    async def action_tidal_login(_sess: dict[str, Any] = Depends(_require_admin_csrf)) -> HTMLResponse:
        try:
            info = await runtime.tidal.start_device_login(quality=runtime.settings.music.tidal_quality)
        except Exception as exc:  # noqa: BLE001 - never expose internal auth exception text
            log.warning("Console Tidal device login failed (%s)", type(exc).__name__)
            return HTMLResponse(
                '<div class="flash error">Failed to start Tidal device login.</div>',
                status_code=500,
            )
        raw_url = str(info.get("verification_url") or "")
        if not raw_url.startswith(("https://", "http://")):
            return HTMLResponse(
                '<div class="flash error">Tidal returned an invalid verification URL.</div>',
                status_code=502,
            )
        url_esc = html.escape(raw_url, quote=True)
        code_esc = html.escape(str(info.get("user_code") or ""), quote=True)
        exp_n = int(info.get("expires_in") or 300)
        return HTMLResponse(
            f'<div class="flash">Authorize Tidal at '
            f'<a href="{url_esc}" target="_blank" rel="noopener noreferrer">{url_esc}</a> '
            f"with code <code>{code_esc}</code> (expires in {exp_n}s). "
            f"Refresh after approving to confirm connection.</div>"
        )

    @app.post("/actions/tidal/logout", response_class=HTMLResponse)
    async def action_tidal_logout(_sess: dict[str, Any] = Depends(_require_admin_csrf)) -> HTMLResponse:
        runtime.tidal.logout()
        return HTMLResponse('<div class="flash">Tidal session cleared.</div>')

    @app.post("/actions/library/save-youtube", response_class=HTMLResponse)
    async def action_save_youtube(
        video_id: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        res = await runtime.router.dispatch_text(f"!saveyt {video_id.strip()}", ident)
        if res is None or not res.ok:
            msg = html.escape(res.reply if res else "Failed to save YouTube track.", quote=True)
            return HTMLResponse(f'<div class="flash error">{msg}</div>', status_code=400)
        return HTMLResponse(f'<div class="flash">{html.escape(res.reply, quote=True)}</div>')

    @app.post("/actions/library/tags", response_class=HTMLResponse)
    async def action_library_tags(
        track_key: str = Form(...),
        genre: str = Form(""),
        mood: str = Form(""),
        bpm: str = Form(""),
        musical_key: str = Form(""),
        bumper: str = Form(""),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("tags", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        key_clean = track_key.strip()
        if not key_clean:
            return HTMLResponse('<div class="flash error">Track key is required.</div>', status_code=400)
        bpm_val: int | None = None
        if bpm.strip():
            try:
                parsed_bpm = int(float(bpm.strip()))
                if 30 <= parsed_bpm <= 300:
                    bpm_val = parsed_bpm
            except ValueError:
                return HTMLResponse('<div class="flash error">BPM must be between 30 and 300.</div>', status_code=400)
        runtime.db.upsert_track_tags(
            key_clean,
            genre=genre.strip() or None,
            mood=mood.strip() or None,
            bpm=bpm_val,
            musical_key=musical_key.strip() or None,
            bumper=bumper.lower() in ("on", "true", "1", "yes"),
        )
        return HTMLResponse(
            f'<div class="flash">Saved tags for <code>{html.escape(key_clean, quote=True)}</code>.</div>'
        )

    @app.post("/actions/blacklist/remove")
    async def action_blacklist_remove(
        track_key: str = Form(...),
        _sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> Response:
        runtime.db.blacklist_remove_flexible(track_key.strip())
        return RedirectResponse("/library", status_code=303)

    @app.post("/actions/library/rescan", response_class=HTMLResponse)
    async def action_rescan(sess: dict[str, Any] = Depends(_require_csrf)) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("play", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        found = await asyncio.to_thread(runtime.library.scan)
        return HTMLResponse(f'<div class="flash">Scanned {len(found)} local tracks.</div>')

    @app.post("/actions/library/upload", response_class=HTMLResponse)
    async def action_library_upload(
        file: UploadFile = File(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("play", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        stem, raw_ext = _sanitize_upload_stem(file.filename, "track")
        allowed_ext = next((e for e in _UPLOAD_AUDIO_EXTS if e == raw_ext), None)
        if allowed_ext is None:
            return HTMLResponse(
                '<div class="flash error">Unsupported audio extension. Allowed: mp3, flac, ogg, opus, wav, m4a.</div>',
                status_code=400,
            )
        payload = await file.read(_MAX_AUDIO_UPLOAD_BYTES + 1)
        if not payload or len(payload) > _MAX_AUDIO_UPLOAD_BYTES:
            return HTMLResponse(
                '<div class="flash error">Audio upload must be non-empty and &lt;= 100 MB.</div>',
                status_code=400,
            )
        uploads_dir = (runtime.paths.music_dir / "uploads").resolve()
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dest = (uploads_dir / f"{stem}{allowed_ext}").resolve()
        if os.path.commonpath([str(uploads_dir), str(dest)]) != str(uploads_dir) or dest.parent != uploads_dir:
            return HTMLResponse('<div class="flash error">Invalid upload filename.</div>', status_code=400)
        await asyncio.to_thread(dest.write_bytes, payload)
        found = await asyncio.to_thread(runtime.library.scan)
        name_esc = html.escape(dest.name, quote=True)
        return HTMLResponse(
            f'<div class="flash">Uploaded <code>{name_esc}</code> and indexed {len(found)} tracks.</div>'
        )

    @app.post("/actions/playlists/create", response_class=HTMLResponse)
    async def action_playlist_create(
        name: str = Form(...),
        description: str = Form(""),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("playlist", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        if name.strip():
            runtime.db.create_playlist(name.strip(), description.strip(), created_by=ident.name)
        return RedirectResponse("/library", status_code=303)

    @app.post("/actions/playlists/add-track")
    async def action_playlist_add_track(
        playlist_name: str = Form(...),
        track_ref: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("playlist", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        pl_clean = playlist_name.strip()
        ref_clean = track_ref.strip()
        if pl_clean and ref_clean:
            pl = runtime.db.get_playlist_by_name(pl_clean)
            pl_id = int(pl["id"]) if pl else runtime.db.create_playlist(pl_clean, created_by=ident.name)
            tracks = await runtime._resolve_single_or_collection(ref_clean, ident)
            for track in tracks:
                runtime.db.add_playlist_track(
                    pl_id, track.track_key, track.title, track.artist, track.platform, track.source
                )
        return RedirectResponse("/library", status_code=303)

    @app.post("/actions/playlists/remove-track")
    async def action_playlist_remove_track(
        playlist_id: int = Form(...),
        track_ref: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("playlist", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        runtime.db.remove_playlist_track(int(playlist_id), track_ref.strip())
        return RedirectResponse("/library", status_code=303)

    @app.post("/actions/playlists/delete")
    async def action_playlist_delete(
        name: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("playlist", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        runtime.db.delete_playlist(name.strip())
        return RedirectResponse("/library", status_code=303)

    # ── Radio ────────────────────────────────────────────────────────────────

    @app.get("/radio", response_class=HTMLResponse)
    async def radio_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        return _TEMPLATES.TemplateResponse(
            request,
            "radio.html",
            _ctx(request, sess, "radio", radio=runtime.radio.status(), cfg=runtime.settings.radio),
        )

    @app.post("/actions/radio/toggle", response_class=HTMLResponse)
    async def action_radio_toggle(state: str = Form(...), sess: dict[str, Any] = Depends(_require_csrf)) -> Response:
        ident = await _web_identity(sess)
        cmd = "!radio on" if state == "on" else "!radio off"
        res = await runtime.router.dispatch_text(cmd, ident)
        if res and not res.ok:
            raise HTTPException(status_code=403, detail=res.reply)
        return RedirectResponse("/radio", status_code=303)

    @app.post("/actions/radio/profile")
    async def action_radio_profile(profile: str = Form(...), sess: dict[str, Any] = Depends(_require_csrf)) -> Response:
        ident = await _web_identity(sess)
        clean = re.sub(r"[^A-Za-z0-9_-]+", "", profile.strip()).lower() or "clear"
        res = await runtime.router.dispatch_text(f"!radio ops {clean}", ident)
        if res and not res.ok:
            raise HTTPException(status_code=400, detail=res.reply)
        return RedirectResponse("/radio", status_code=303)

    # ── Doctrine, Memory & Knowledge Graph ───────────────────────────────────

    @app.get("/doctrine", response_class=HTMLResponse)
    async def doctrine_page(request: Request, q: str = "", sess: dict[str, Any] = Depends(_require_user)) -> Response:
        ident = await _web_identity(sess)
        allowed = runtime.rights.allowed_classifications(ident)
        docs = runtime.db.list_doctrine_docs(allowed)
        hits = await runtime.doctrine.search(q, ident, top_k=6) if q.strip() else []
        kg = runtime.db.search_kg_facts("", limit=15)
        mem = runtime.db.search_user_memory(ident.uid, "", limit=15)
        return _TEMPLATES.TemplateResponse(
            request,
            "doctrine.html",
            _ctx(
                request,
                sess,
                "doctrine",
                query=q,
                docs=docs,
                hits=hits,
                allowed_classes=sorted(allowed),
                kg_facts=kg,
                memories=mem,
            ),
        )

    @app.post("/actions/doctrine/save", response_class=HTMLResponse)
    async def action_doctrine_save(
        filename: str = Form(...),
        content: str = Form(...),
        sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> HTMLResponse:
        try:
            info = await runtime.doctrine.write_and_ingest(filename, content)
            src_esc = html.escape(str(info["source"]), quote=True)
            cls_esc = html.escape(str(info["classification"]), quote=True)
            chunks_n = int(info["chunks"])
            return HTMLResponse(
                f'<div class="flash">Saved &amp; indexed {src_esc} [{cls_esc}] ({chunks_n} chunks).</div>'
            )
        except ValueError:
            log.warning("Rejected doctrine save: invalid path")
            return HTMLResponse('<div class="flash error">Invalid doctrine filename or path.</div>', status_code=400)

    @app.post("/actions/doctrine/upload", response_class=HTMLResponse)
    async def action_doctrine_upload(
        file: UploadFile = File(...),
        subdir: str = Form("uploads"),
        _sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> HTMLResponse:
        stem, raw_ext = _sanitize_upload_stem(file.filename, "doctrine")
        if raw_ext != ".md":
            return HTMLResponse(
                '<div class="flash error">Only Markdown (<code>.md</code>) files may be uploaded to Doctrine.</div>',
                status_code=400,
            )
        raw_bytes = await file.read(_MAX_DOC_UPLOAD_BYTES + 1)
        if not raw_bytes or len(raw_bytes) > _MAX_DOC_UPLOAD_BYTES:
            return HTMLResponse(
                '<div class="flash error">Markdown upload must be non-empty and &lt;= 2 MB.</div>',
                status_code=400,
            )
        safe_sub = re.sub(r"[^A-Za-z0-9_-]+", "_", subdir.strip()).strip("_")[:40] or "uploads"
        rel_name = f"{safe_sub}/{stem}.md"
        try:
            text = raw_bytes.decode("utf-8")
            info = await runtime.doctrine.write_and_ingest(rel_name, text)
            src_esc = html.escape(str(info["source"]), quote=True)
            cls_esc = html.escape(str(info["classification"]), quote=True)
            chunks_n = int(info["chunks"])
            return HTMLResponse(
                f'<div class="flash">Uploaded &amp; indexed {src_esc} [{cls_esc}] ({chunks_n} chunks).</div>'
            )
        except (UnicodeDecodeError, ValueError):
            return HTMLResponse(
                '<div class="flash error">Invalid UTF-8 Markdown upload.</div>',
                status_code=400,
            )

    @app.post("/actions/doctrine/reindex", response_class=HTMLResponse)
    async def action_doctrine_reindex(sess: dict[str, Any] = Depends(_require_admin_csrf)) -> HTMLResponse:
        stats = await runtime.doctrine.reindex_all()
        return HTMLResponse(
            f'<div class="flash">Reindexed {int(stats["docs"])} docs ({int(stats["chunks"])} chunks).</div>'
        )

    @app.post("/actions/doctrine/export", response_class=HTMLResponse)
    async def action_doctrine_export(
        source: str = Form(...),
        fmt: str = Form("pdf"),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("export", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        allowed = runtime.rights.allowed_classifications(ident)
        docs = {d["source"]: d for d in runtime.db.list_doctrine_docs(allowed)}
        if source not in docs:
            return HTMLResponse('<div class="flash error">Document outside your clearance.</div>', status_code=403)
        p = runtime.doctrine.safe_path(source)
        if not p or not p.is_file():
            return HTMLResponse('<div class="flash error">Source file missing.</div>', status_code=404)
        try:
            out = await export_markdown_document(
                p.read_text(encoding="utf-8"), stem=p.stem, fmt=fmt, exports_dir=runtime.paths.exports_dir
            )
            out_esc = html.escape(out.name, quote=True)
            return HTMLResponse(f'<div class="flash">Exported {out_esc} successfully.</div>')
        except Exception as exc:
            log.warning("Doctrine export failed (%s)", type(exc).__name__)
            return HTMLResponse(
                '<div class="flash error">Document export failed; check server logs for details.</div>',
                status_code=500,
            )

    # ── Star Citizen Economy, Terminal OCR & Wing Planner (`E2`) ─────────────

    @app.get("/economy", response_class=HTMLResponse)
    async def economy_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        ident = await _web_identity(sess)
        is_analyst = runtime.rights.effective_role(ident) >= Role.ANALYST
        pending_reviews = runtime.db.list_ingest_jobs(status="NEEDS_REVIEW", limit=12) if is_analyst else []
        return _TEMPLATES.TemplateResponse(
            request,
            "economy.html",
            _ctx(
                request,
                sess,
                "economy",
                ores=ORE_CATALOG,
                methods=REFINERY_METHODS,
                work_orders=runtime.db.list_work_orders(20),
                fleet=runtime.db.list_fleet(),
                terminal_snapshots=runtime.db.list_terminal_snapshots("", limit=12),
                logistics_jobs=runtime.db.list_logistics_jobs(limit=12),
                ocr_ingest_available=runtime.ocr_ingest_available,
                is_analyst=is_analyst,
                pending_ingest_reviews=pending_reviews,
            ),
        )

    @app.post("/actions/economy/refine", response_class=HTMLResponse)
    async def action_refine(
        ore: str = Form(...),
        scu: float = Form(...),
        method: str = Form("dinyx"),
        _sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        try:
            r = calculate_refinery(ore, scu, method)
            ore_esc = html.escape(str(r["ore"]), quote=True)
            method_esc = html.escape(str(r["method"]), quote=True)
            input_scu = float(r["input_scu"])
            refined_scu = float(r["refined_scu"])
            yield_pct = int(r["yield_pct"])
            fee = int(r["refinery_fee_auec"])
            net = int(r["net_profit_auec"])
            gain = int(r["refining_gain_auec"])
            dur = float(r["duration_minutes"])
            return HTMLResponse(
                f'<div class="flash"><strong>{ore_esc}</strong> ({input_scu:g} SCU, '
                f"{method_esc}): <strong>{refined_scu:g} SCU</strong> refined "
                f"({yield_pct}%) | Fee: {fee:,} aUEC | "
                f"Net Profit: <strong>{net:,} aUEC</strong> "
                f"(+{gain:,} vs raw) | Time: {dur:g} min</div>"
            )
        except ValueError:
            log.warning("Invalid refinery calculator request")
            return HTMLResponse(
                '<div class="flash error">Invalid ore, SCU, or refinery method.</div>', status_code=400
            )

    @app.post("/actions/economy/ocr-terminal", response_class=HTMLResponse)
    async def action_ocr_terminal(
        file: UploadFile = File(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("trade", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        _stem, raw_ext = _sanitize_upload_stem(file.filename, "terminal")
        mime_type = _UPLOAD_IMG_MIMES.get(raw_ext)
        if mime_type is None:
            return HTMLResponse(
                '<div class="flash error">Unsupported image format. Allowed: png, jpg, jpeg, webp.</div>',
                status_code=400,
            )
        img_bytes = await file.read(_MAX_IMG_UPLOAD_BYTES + 1)
        if not img_bytes or len(img_bytes) > _MAX_IMG_UPLOAD_BYTES:
            return HTMLResponse(
                '<div class="flash error">Screenshot must be non-empty and &lt;= 16 MB.</div>',
                status_code=400,
            )
        snap = await runtime.economy.ingest_terminal_screenshot(
            img_bytes,
            mime_type,
            llm=runtime.llm,
            source="web_upload",
            created_by=ident.name,
        )
        if snap is None:
            return HTMLResponse(
                '<div class="flash error">Vision LLM could not extract terminal pricing from screenshot.</div>',
                status_code=422,
            )
        term_esc = html.escape(str(snap["terminal_name"]), quote=True)
        cnt = int(snap["count"])
        return HTMLResponse(
            f'<div class="flash">Captured <strong>{term_esc}</strong> ({cnt} commodities indexed for !trade).</div>'
        )

    @app.post("/actions/economy/ingest-screenshots", response_class=HTMLResponse)
    async def action_ingest_screenshots(
        files: list[UploadFile] = File(...),
        batch_id: str | None = Form(default=None),
        source_channel: str = Form(default="operator_console"),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("trade", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        if runtime.ocr_worker is None:
            return HTMLResponse(
                '<div class="flash error">OCR ingest worker is unavailable.</div>',
                status_code=503,
            )
        if not files or len(files) > MAX_BATCH_FILES:
            return HTMLResponse(
                f'<div class="flash error">Upload between 1 and {MAX_BATCH_FILES} screenshots per request.</div>',
                status_code=400,
            )
        clean_batch = (batch_id or "").strip() or None
        clean_channel = (source_channel or "").strip() or "operator_console"
        staged: list[tuple[str, bytes]] = []
        total_bytes = 0
        for upload in files:
            filename = upload.filename or "upload.png"
            ext = Path(filename).suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                return HTMLResponse(
                    '<div class="flash error">Unsupported image format. Allowed: png, jpg, jpeg, webp.</div>',
                    status_code=400,
                )
            content = await upload.read(MAX_SCREENSHOT_BYTES + 1)
            if len(content) > MAX_SCREENSHOT_BYTES:
                return HTMLResponse(
                    '<div class="flash error">Screenshot exceeds 16 MB limit.</div>',
                    status_code=413,
                )
            if not content:
                return HTMLResponse(
                    '<div class="flash error">Screenshot file is empty.</div>',
                    status_code=400,
                )
            if not _has_valid_image_magic(content):
                return HTMLResponse(
                    '<div class="flash error">Screenshot file is not a valid image.</div>',
                    status_code=400,
                )
            total_bytes += len(content)
            if total_bytes > MAX_BATCH_BYTES:
                return HTMLResponse(
                    '<div class="flash error">Batch exceeds 64 MB limit.</div>',
                    status_code=413,
                )
            staged.append((filename, content))

        owner_key = str(sess.get("user_id") or sess.get("username") or "")
        queued = 0
        deduped = 0
        for filename, content in staged:
            try:
                res = await runtime.ocr_worker.enqueue_file(
                    owner_key=owner_key,
                    source_channel=clean_channel,
                    file_bytes=content,
                    filename=filename,
                    uploads_dir=runtime.paths.data_dir / "ingest_uploads",
                    batch_id=clean_batch,
                )
            except ValueError:
                log.warning("Invalid screenshot upload request")
                return HTMLResponse(
                    '<div class="flash error">Invalid screenshot file or parameters.</div>',
                    status_code=400,
                )
            if res.deduplicated:
                deduped += 1
            else:
                queued += 1
        batch_note = f" (batch <code>{html.escape(clean_batch, quote=True)}</code>)" if clean_batch else ""
        dedup_note = f" ({deduped} deduplicated)" if deduped else ""
        return HTMLResponse(
            f'<div class="flash">Queued <strong>{queued}</strong> screenshot(s) for background OCR'
            f"{batch_note}{dedup_note}.</div>"
        )

    @app.post("/actions/economy/ingest-review/{ingest_job_id}", response_class=HTMLResponse)
    async def action_ingest_review(
        ingest_job_id: int,
        decision: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        if runtime.rights.effective_role(ident) < Role.ANALYST:
            raise HTTPException(status_code=403, detail="Analyst role required")
        if runtime.ocr_worker is None:
            return HTMLResponse(
                '<div class="flash error">OCR ingest worker is unavailable.</div>',
                status_code=503,
            )
        action = decision.strip().lower()
        if action not in ("approve", "reject"):
            return HTMLResponse(
                '<div class="flash error">Invalid review action.</div>',
                status_code=400,
            )
        reviewer_key = str(sess.get("user_id") or sess.get("username") or "")
        try:
            res = await apply_ingest_review(
                runtime.ocr_worker,
                ingest_job_id,
                IngestReviewDecision(action=action),  # type: ignore[arg-type]
                reviewer_key,
            )
        except HTTPException as exc:
            err_msg = {
                404: "Ingest job not found.",
                409: "Ingest job is not awaiting review.",
            }.get(exc.status_code, "Unable to apply review decision to this job.")
            return HTMLResponse(f'<div class="flash error">{err_msg}</div>', status_code=exc.status_code)
        job_id_esc = html.escape(str(int(ingest_job_id)), quote=True)
        status_label = "VERIFIED" if res.get("status") == "VERIFIED" else "REJECTED"
        return HTMLResponse(
            '<div id="ingest-review-out" hx-swap-oob="innerHTML">'
            f'<div class="flash">Job <strong>#{job_id_esc}</strong> marked <strong>{status_label}</strong>.</div>'
            "</div>",
            status_code=200,
        )

    @app.post("/actions/economy/crew", response_class=HTMLResponse)
    async def action_economy_crew(
        mission: str = Form("combat"),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        clean_mission = re.sub(r"[^A-Za-z0-9 _-]+", "", mission).strip()[:40] or "combat"
        res = await runtime.router.dispatch_text(f"!crew {clean_mission}", ident)
        if res is None or not res.ok:
            msg = html.escape(res.reply if res else "Wing planner unavailable.", quote=True)
            return HTMLResponse(f'<div class="flash error">{msg}</div>', status_code=400)
        return HTMLResponse(f'<div class="flash"><pre style="margin:0">{html.escape(res.reply)}</pre></div>')

    @app.post("/actions/economy/sync-ships", response_class=HTMLResponse)
    async def action_sync_ships(
        markdown_text: str = Form(...),
        _sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> HTMLResponse:
        res = sync_ship_list_to_db(runtime.db, markdown_text)
        return HTMLResponse(
            f'<div class="flash">Synced {res["ships"]} ships across {res["owners"]} hangar profiles.</div>'
        )

    @app.post("/actions/economy/workorder/{wo_id}/done")
    async def action_workorder_done(
        wo_id: int,
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> Response:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("workorder", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        runtime.db.delete_work_order(wo_id)
        return RedirectResponse("/economy", status_code=303)

    @app.post("/actions/economy/workorders/clear")
    async def action_workorders_clear(
        _sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> Response:
        runtime.db.clear_work_orders()
        return RedirectResponse("/economy", status_code=303)

    @app.post("/actions/economy/patchdiff", response_class=HTMLResponse)
    async def action_economy_patchdiff(
        label: str = Form(""),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        ident = await _web_identity(sess)
        res = await runtime.router.dispatch_text(f"!patchdiff {label.strip()}".strip(), ident)
        if res is None or not res.ok:
            msg = html.escape(res.reply if res else "Patch diff unavailable.", quote=True)
            return HTMLResponse(f'<div class="flash error">{msg}</div>', status_code=403)
        return HTMLResponse(f'<div class="flash"><pre style="margin:0">{html.escape(res.reply)}</pre></div>')

    # ── History, Lyrics & AI Harness ─────────────────────────────────────────

    @app.get("/history", response_class=HTMLResponse)
    async def history_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        return _TEMPLATES.TemplateResponse(
            request,
            "history.html",
            _ctx(request, sess, "history", history=runtime.db.recent_plays(100)),
        )

    @app.post("/actions/lyrics", response_class=HTMLResponse)
    async def action_lyrics(
        title: str = Form(""),
        artist: str = Form(""),
        _sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        q_title = title.strip()
        q_artist = artist.strip()
        if not q_title and runtime.music.current is not None:
            q_title = runtime.music.current.title
            q_artist = q_artist or runtime.music.current.artist
        if not q_title:
            return HTMLResponse(
                '<div class="flash error">Enter a song title or play a track first.</div>',
                status_code=400,
            )
        text = await fetch_lyrics(q_title, q_artist)
        if not text:
            title_esc = html.escape(q_title, quote=True)
            return HTMLResponse(f'<div class="flash error">No lyrics found for {title_esc}.</div>')
        return HTMLResponse(
            f'<div class="flash"><pre style="margin:0;white-space:pre-wrap;max-height:24rem;overflow:auto">'
            f"{html.escape(text[:6000])}</pre></div>"
        )

    @app.get("/harness", response_class=HTMLResponse)
    async def harness_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        ident = await _web_identity(sess)
        can_analyst = runtime.rights.check_command("analyst", ident)[0]
        return _TEMPLATES.TemplateResponse(
            request,
            "harness.html",
            _ctx(request, sess, "harness", can_analyst=can_analyst),
        )

    @app.post("/actions/harness/run", response_class=HTMLResponse)
    async def action_harness_run(
        request: Request,
        prompt: str = Form(...),
        sess: dict[str, Any] = Depends(_require_csrf),
    ) -> HTMLResponse:
        form = await request.form()
        ident = await _web_identity(sess)
        want_analyst = form.get("analyst") == "on"
        target_cmd = "analyst" if want_analyst else "ask"
        ok, reason = runtime.rights.check_command(target_cmd, ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        dry_run = (form.get("dry_run") == "on") if form.get("_dry_run_present") == "1" else True
        fresh = form.get("fresh") == "on"
        clean_prompt = prompt.strip()
        if not clean_prompt:
            return HTMLResponse('<div class="flash error">Prompt is required.</div>', status_code=400)

        hits = await runtime.doctrine.search(clean_prompt, ident) if runtime.settings.rag.enabled else []
        mems = runtime.db.search_user_memory(ident.uid or ident.name, clean_prompt, limit=3)
        kgs = runtime.db.search_kg_facts(clean_prompt, limit=3)
        packed = runtime.skills.packed_prompt_block(runtime.rights.effective_role(ident))
        context: list[str] = []
        for h in hits:
            p = h.payload
            context.append(f"[Doctrine: {p['source']} ({p['classification']}) — {p['heading']}]\n{p['content']}")
        if mems:
            context.append("User memory:\n" + "\n".join(f"- {m['fact']}" for m in mems))
        if kgs:
            context.append("Org knowledge graph:\n" + "\n".join(f"- {k['subject']}: {k['fact']}" for k in kgs))
        if packed:
            context.append(packed)

        disposer: BrainDisposer | None = None
        dry_recorder: _DryRunDisposer | None = None
        if not want_analyst:
            if dry_run:
                dry_recorder = _DryRunDisposer(runtime.disposer)
                disposer = dry_recorder
            else:
                disposer = runtime.disposer

        reply = await runtime.llm.chat(
            clean_prompt,
            session_key=f"{ident.uid or ident.name}:harness:{'analyst' if want_analyst else 'chat'}",
            context_blocks=context,
            analyst=want_analyst,
            fresh=fresh,
            disposer=disposer,
            caller=ident,
        )

        doc_list = "".join(
            f"<li><code>{html.escape(str(h.payload['source']), quote=True)}</code> "
            f"[{html.escape(str(h.payload['classification']), quote=True)}] — "
            f"{html.escape(str(h.payload['heading']), quote=True)}</li>"
            for h in hits
        ) or '<li class="muted">None</li>'
        mem_list = (
            "".join(f"<li>{html.escape(str(m['fact']), quote=True)}</li>" for m in mems)
            or '<li class="muted">None</li>'
        )
        kg_list = (
            "".join(
                f"<li><strong>{html.escape(str(k['subject']), quote=True)}</strong>: "
                f"{html.escape(str(k['fact']), quote=True)}</li>"
                for k in kgs
            )
            or '<li class="muted">None</li>'
        )
        tool_html = ""
        if dry_recorder is not None:
            if dry_recorder.recorded:
                t_items = "".join(
                    f"<li><span class=\"badge\">{html.escape(r['status'], quote=True)}</span> "
                    f"<code>!{html.escape(r['command'], quote=True)} {html.escape(r['args'], quote=True)}</code> — "
                    f"{html.escape(r['reason'], quote=True)}</li>"
                    for r in dry_recorder.recorded
                )
            else:
                t_items = '<li class="muted">No tool calls proposed (dry-run active).</li>'
            tool_html = f"<h3>Dry-Run Tool Proposals</h3><ul class=\"log-list\">{t_items}</ul>"

        mode_badge = "DRY-RUN" if dry_run else "LIVE TOOLS"
        return HTMLResponse(
            f'<div class="card">'
            f'<div class="row between"><h3>Model Reply</h3><span class="badge">{mode_badge}</span></div>'
            f'<pre style="white-space:pre-wrap">{html.escape(reply)}</pre>'
            f"{tool_html}"
            f"<h3>Retrieved Context</h3>"
            f'<div class="grid"><div><strong>Doctrine ({len(hits)})</strong>'
            f'<ul class="log-list">{doc_list}</ul></div>'
            f'<div><strong>Memory ({len(mems)}) &amp; KG ({len(kgs)})</strong>'
            f'<ul class="log-list">{mem_list}{kg_list}</ul></div></div>'
            f"</div>"
        )

    # ── Settings, Rights, Users & Diagnostics (`Track B7`) ───────────────────

    def _initial_npu_status() -> dict[str, Any]:
        if not runtime.settings.npu_enabled:
            return {
                "enabled": False,
                "online": False,
                "badge_class": "",
                "label": "NPU Disabled",
                "detail": "Enable Hailo-10H NPU offload to monitor /metrics.",
                "trigger": "",
            }
        return {
            "enabled": True,
            "online": False,
            "badge_class": "warn",
            "label": "Checking NPU...",
            "detail": runtime.settings.npu_hub_url,
            "trigger": "load, every 15s",
        }

    async def _probe_npu_hub_status() -> dict[str, Any]:
        cfg = runtime.settings
        if not cfg.npu_enabled:
            return _initial_npu_status()
        base = cfg.npu_hub_url.strip().rstrip("/")
        parsed = urlparse(base)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return {
                "enabled": True,
                "online": False,
                "badge_class": "warn",
                "label": "NPU Offline (Fail-Open)",
                "detail": "Invalid NPU hub URL.",
                "trigger": "every 15s",
            }
        if not npu_hub_url_allowed(base):
            return {
                "enabled": True,
                "online": False,
                "badge_class": "warn",
                "label": "NPU Offline (Fail-Open)",
                "detail": "Invalid NPU hub URL.",
                "trigger": "every 15s",
            }
        timeout_s = max(0.05, min(2.0, float(cfg.npu_timeout_s)))
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                res = await asyncio.wait_for(client.get(f"{base}/metrics"), timeout=timeout_s)
                probe_path = "/metrics"
                if res.status_code in (404, 405):
                    res = await asyncio.wait_for(client.get(f"{base}/health"), timeout=timeout_s)
                    probe_path = "/health"
            if res.status_code == 200:
                return {
                    "enabled": True,
                    "online": True,
                    "badge_class": "ok",
                    "label": "NPU Online",
                    "detail": f"{base}{probe_path} (HTTP 200)",
                    "trigger": "every 15s",
                }
            return {
                "enabled": True,
                "online": False,
                "badge_class": "warn",
                "label": "NPU Offline (Fail-Open)",
                "detail": f"{base}{probe_path} returned HTTP {res.status_code}",
                "trigger": "every 15s",
            }
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
            return {
                "enabled": True,
                "online": False,
                "badge_class": "warn",
                "label": "NPU Offline (Fail-Open)",
                "detail": f"{base} unreachable ({type(exc).__name__})",
                "trigger": "every 15s",
            }

    @app.get("/partials/npu-status", response_class=HTMLResponse)
    async def partial_npu_status(request: Request, _sess: dict[str, Any] = Depends(_require_user)) -> Response:
        status = await _probe_npu_hub_status()
        return _TEMPLATES.TemplateResponse(request, "partials/npu_status.html", {"npu_status": status})

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        is_admin = Role.parse(str(sess.get("role", ""))) >= Role.ADMIN
        ts_groups = (
            await runtime.ipc.list_server_groups() if (runtime.ipc.connected and runtime.ipc.ts_connected) else []
        )
        aliases_text = "\n".join(f"{k} = {v}" for k, v in sorted(runtime.settings.voice.user_aliases.items()))
        command_overrides_text = _format_command_overrides_text(runtime.settings.rights.command_overrides)
        return _TEMPLATES.TemplateResponse(
            request,
            "settings.html",
            _ctx(
                request,
                sess,
                "settings",
                cfg=runtime.settings,
                available_profiles=BUILTIN_PROFILES,
                npu_status=_initial_npu_status(),
                aliases_text=aliases_text,
                command_overrides_text=command_overrides_text,
                ts_server_groups=ts_groups,
                secrets_status=runtime.secrets.status_summary(),
                tidal_status=runtime.tidal.status(
                    tidal_token=runtime.secrets.tidal_token,
                    tidal_refresh_token=runtime.secrets.tidal_refresh_token,
                    quality=runtime.settings.music.tidal_quality,
                ),
                users=runtime.db.list_users() if is_admin else [],
                is_admin=is_admin,
            ),
        )

    @app.post("/actions/settings/save", response_class=HTMLResponse)
    async def action_settings_save(
        request: Request, _sess: dict[str, Any] = Depends(_require_admin_csrf)
    ) -> HTMLResponse:
        form = await request.form()
        updated = runtime.settings.model_copy(deep=True)
        full_form = form.get("_checkboxes_present") == "1"
        rights_form = form.get("_rights_present") == "1"

        def _chk(key: str, current: bool) -> bool:
            if full_form:
                return form.get(key) == "on"
            if key in form:
                return str(form.get(key)).lower() in ("on", "true", "1")
            return current

        if "bot_nickname" in form and str(form.get("bot_nickname")).strip():
            updated.bot_nickname = str(form.get("bot_nickname")).strip()
        if "default_volume" in form and str(form.get("default_volume")).strip():
            updated.default_volume = max(0.0, min(100.0, float(str(form.get("default_volume")))))
        if "idle_channel" in form:
            updated.idle_channel = str(form.get("idle_channel") or "").strip()
        updated.auto_follow = _chk("auto_follow", updated.auto_follow)

        # Runtime Tier, Domain Profiles & Hailo-10H NPU
        if "runtime_tier" in form and str(form.get("runtime_tier")) in ("solo_legacy", "hybrid_npu", "org_full"):
            updated.runtime_tier = str(form.get("runtime_tier"))  # type: ignore[assignment]
        if "_profiles_present" in form or "active_profiles" in form:
            raw_profiles = [str(v).strip() for v in form.getlist("active_profiles") if str(v).strip()]
            expanded: list[str] = []
            for item in raw_profiles:
                expanded.extend(part.strip() for part in item.split(",") if part.strip())
            cleaned, reason = classify_active_profiles(expanded)
            if reason is not None:
                log.warning("Rejected active profiles")
                return HTMLResponse(
                    f'<div class="flash error">{html.escape(reason)}</div>',
                    status_code=400,
                )
            updated.active_profiles = cleaned
        updated.npu_enabled = _chk("npu_enabled", updated.npu_enabled)
        if "npu_hub_url" in form:
            updated.npu_hub_url = str(form.get("npu_hub_url") or "").strip()
        if "npu_timeout_s" in form and str(form.get("npu_timeout_s")).strip():
            try:
                updated.npu_timeout_s = max(0.05, min(60.0, float(str(form.get("npu_timeout_s")))))
            except ValueError:
                return HTMLResponse(
                    '<div class="flash error">NPU Timeout must be a valid number (0.05–60 seconds).</div>',
                    status_code=400,
                )
        updated.vision_triage_enabled = _chk("vision_triage_enabled", updated.vision_triage_enabled)
        updated.music_radio_enabled = _chk("music_radio_enabled", updated.music_radio_enabled)
        if "vision_min_confidence" in form and str(form.get("vision_min_confidence")).strip():
            try:
                updated.vision_min_confidence = float(str(form.get("vision_min_confidence")))
            except ValueError:
                return HTMLResponse(
                    '<div class="flash error">Vision minimum confidence must be a number from 0 to 1.</div>',
                    status_code=400,
                )
        if "vision_vlm_model" in form:
            updated.vision_vlm_model = str(form.get("vision_vlm_model") or "").strip()
        updated.duplex_audit_tap_enabled = _chk("duplex_audit_tap_enabled", updated.duplex_audit_tap_enabled)

        # HUD
        updated.hud.enabled = _chk("hud_enabled", updated.hud.enabled)
        updated.hud.update_client_description = _chk(
            "hud_update_client_description", updated.hud.update_client_description
        )
        updated.hud.announce_now_playing = _chk(
            "hud_announce_now_playing", updated.hud.announce_now_playing
        )
        if "hud_channel_id" in form and str(form.get("hud_channel_id")).strip():
            updated.hud.hud_channel_id = max(0, int(float(str(form.get("hud_channel_id")))))
        if "hud_min_interval_sec" in form and str(form.get("hud_min_interval_sec")).strip():
            updated.hud.min_interval_sec = max(2.0, min(300.0, float(str(form.get("hud_min_interval_sec")))))

        # LLM & Persona
        updated.llm.enabled = _chk("llm_enabled", updated.llm.enabled)
        if "llm_backend" in form and str(form.get("llm_backend")) in ("auto", "ollama", "llama_server"):
            updated.llm.backend = str(form.get("llm_backend"))  # type: ignore[assignment]
        if "llm_primary_url" in form and str(form.get("llm_primary_url")).strip():
            updated.llm.primary_url = str(form.get("llm_primary_url")).strip()
        if "llm_primary_model" in form and str(form.get("llm_primary_model")).strip():
            updated.llm.primary_model = str(form.get("llm_primary_model")).strip()
        if "llm_fallback_url" in form:
            updated.llm.fallback_url = str(form.get("llm_fallback_url") or "").strip()
        if "llm_fallback_model" in form:
            updated.llm.fallback_model = str(form.get("llm_fallback_model") or "").strip()
        updated.llm.analyst_enabled = _chk("llm_analyst_enabled", updated.llm.analyst_enabled)
        if "llm_analyst_url" in form and str(form.get("llm_analyst_url")).strip():
            updated.llm.analyst_url = str(form.get("llm_analyst_url")).strip()
        if "llm_analyst_model" in form and str(form.get("llm_analyst_model")).strip():
            updated.llm.analyst_model = str(form.get("llm_analyst_model")).strip()
        if "llm_vision_url" in form:
            updated.llm.vision_url = str(form.get("llm_vision_url") or "").strip()
        if "llm_vision_model" in form:
            updated.llm.vision_model = str(form.get("llm_vision_model") or "").strip()
        if "llm_embedding_url" in form and str(form.get("llm_embedding_url")).strip():
            updated.llm.embedding_url = str(form.get("llm_embedding_url")).strip()
        if "llm_embedding_model" in form and str(form.get("llm_embedding_model")).strip():
            updated.llm.embedding_model = str(form.get("llm_embedding_model")).strip()
        if "llm_rerank_url" in form:
            updated.llm.rerank_url = str(form.get("llm_rerank_url") or "").strip()
        if "llm_rerank_model" in form:
            updated.llm.rerank_model = str(form.get("llm_rerank_model") or "").strip()
        if "llm_temperature" in form and str(form.get("llm_temperature")).strip():
            updated.llm.temperature = max(0.0, min(2.0, float(str(form.get("llm_temperature")))))
        if "llm_history_ttl_hours" in form and str(form.get("llm_history_ttl_hours")).strip():
            updated.llm.history_ttl_hours = max(0.25, min(72.0, float(str(form.get("llm_history_ttl_hours")))))
        if "llm_max_tokens" in form and str(form.get("llm_max_tokens")).strip():
            updated.llm.max_tokens = max(64, min(65536, int(float(str(form.get("llm_max_tokens"))))))
        if "llm_analyst_max_tokens" in form and str(form.get("llm_analyst_max_tokens")).strip():
            updated.llm.analyst_max_tokens = max(
                256, min(65536, int(float(str(form.get("llm_analyst_max_tokens")))))
            )
        if "llm_num_ctx" in form and str(form.get("llm_num_ctx")).strip():
            updated.llm.num_ctx = max(2048, min(262144, int(float(str(form.get("llm_num_ctx"))))))
        if "llm_persona_prompt" in form and str(form.get("llm_persona_prompt")).strip():
            updated.llm.persona_prompt = str(form.get("llm_persona_prompt")).strip()
        updated.llm.cache_prompt = _chk("llm_cache_prompt", updated.llm.cache_prompt)
        updated.llm.enable_tool_calling = _chk("llm_enable_tool_calling", updated.llm.enable_tool_calling)

        # RAG
        updated.rag.enabled = _chk("rag_enabled", updated.rag.enabled)
        updated.rag.auto_watch_file_drop = _chk("rag_auto_watch_file_drop", updated.rag.auto_watch_file_drop)
        if "rag_top_k" in form and str(form.get("rag_top_k")).strip():
            updated.rag.top_k = max(1, min(25, int(float(str(form.get("rag_top_k"))))))
        if "rag_chunk_max_chars" in form and str(form.get("rag_chunk_max_chars")).strip():
            updated.rag.chunk_max_chars = max(200, min(4000, int(float(str(form.get("rag_chunk_max_chars"))))))
        if "rag_rrf_k" in form and str(form.get("rag_rrf_k")).strip():
            updated.rag.rrf_k = max(1, min(200, int(float(str(form.get("rag_rrf_k"))))))
        if "rag_default_classification" in form and str(form.get("rag_default_classification")).strip():
            updated.rag.default_classification = str(form.get("rag_default_classification")).strip().lower()

        # Voice
        if "voice_mode" in form and str(form.get("voice_mode")) in ("off", "cascaded", "duplex"):
            updated.voice.mode = str(form.get("voice_mode"))  # type: ignore[assignment]
        if "voice_wake_words" in form:
            updated.voice.wake_words = _split_csv(str(form.get("voice_wake_words") or ""))
        if "voice_whisper_url" in form and str(form.get("voice_whisper_url")).strip():
            updated.voice.whisper_url = str(form.get("voice_whisper_url")).strip()
        if "voice_whisper_model" in form:
            updated.voice.whisper_model = str(form.get("voice_whisper_model") or "").strip()
        if "voice_piper_model_path" in form and str(form.get("voice_piper_model_path")).strip():
            updated.voice.piper_model_path = str(form.get("voice_piper_model_path")).strip()
        if "voice_silero_vad_path" in form and str(form.get("voice_silero_vad_path")).strip():
            updated.voice.silero_vad_path = str(form.get("voice_silero_vad_path")).strip()
        if "voice_duplex_ws_url" in form and str(form.get("voice_duplex_ws_url")).strip():
            updated.voice.duplex_ws_url = str(form.get("voice_duplex_ws_url")).strip()
        if "voice_vad_threshold" in form and str(form.get("voice_vad_threshold")).strip():
            updated.voice.vad_threshold = max(0.05, min(0.95, float(str(form.get("voice_vad_threshold")))))
        if "voice_silence_ms" in form and str(form.get("voice_silence_ms")).strip():
            updated.voice.silence_ms = max(200, min(3000, int(float(str(form.get("voice_silence_ms"))))))
        if "voice_duck_volume" in form and str(form.get("voice_duck_volume")).strip():
            updated.voice.duck_volume = max(0.0, min(100.0, float(str(form.get("voice_duck_volume")))))
        if "voice_max_utterance_sec" in form and str(form.get("voice_max_utterance_sec")).strip():
            updated.voice.max_utterance_sec = max(5.0, min(180.0, float(str(form.get("voice_max_utterance_sec")))))
        updated.voice.reply_in_voice = _chk("voice_reply_in_voice", updated.voice.reply_in_voice)
        updated.voice.stream_tts = _chk("voice_stream_tts", updated.voice.stream_tts)
        if "voice_user_aliases" in form:
            updated.voice.user_aliases = _parse_user_aliases_text(str(form.get("voice_user_aliases") or ""))
        if "valheim_server_dir" in form:
            updated.valheim.server_dir = str(form.get("valheim_server_dir") or "").strip()
        if "valheim_strata_url" in form:
            updated.valheim.strata_url = str(form.get("valheim_strata_url") or "").strip()
        if "valheim_strata_model" in form:
            updated.valheim.strata_model = str(form.get("valheim_strata_model") or "").strip()

        # Music & Radio
        if "music_blocked_genres" in form:
            updated.music.blocked_genres = _split_csv(str(form.get("music_blocked_genres") or ""))
        updated.music.loudnorm = _chk("music_loudnorm", updated.music.loudnorm)
        updated.music.allow_lan_streams = _chk("music_allow_lan_streams", updated.music.allow_lan_streams)
        updated.music.save_youtube_to_library = _chk(
            "music_save_youtube_to_library", updated.music.save_youtube_to_library
        )
        if "music_crossfade_ms" in form and str(form.get("music_crossfade_ms")).strip():
            updated.music.crossfade_ms = max(0, min(5000, int(float(str(form.get("music_crossfade_ms"))))))
        if "music_allowed_stream_hosts" in form:
            updated.music.allowed_stream_hosts = _split_csv(str(form.get("music_allowed_stream_hosts") or ""))
        if "music_tidal_bridge_url" in form:
            updated.music.tidal_bridge_url = str(form.get("music_tidal_bridge_url") or "").strip()
        if "music_tidal_quality" in form:
            tq = str(form.get("music_tidal_quality") or "").strip().upper()
            if tq in ("LOW", "HIGH", "LOSSLESS", "HI_RES_LOSSLESS"):
                updated.music.tidal_quality = tq  # type: ignore[assignment]

        if "radio_station_name" in form and str(form.get("radio_station_name")).strip():
            updated.radio.station_name = str(form.get("radio_station_name")).strip()
        if "radio_icecast_url" in form:
            updated.radio.icecast_url = str(form.get("radio_icecast_url") or "").strip()
        if "radio_enabled_present" in form or full_form:
            updated.radio.enabled = form.get("radio_enabled") == "on"
        else:
            updated.radio.enabled = runtime.radio.enabled
        updated.radio.dead_air_fill = _chk("radio_dead_air_fill", updated.radio.dead_air_fill)
        updated.radio.harmonic_mixing = _chk("radio_harmonic_mixing", updated.radio.harmonic_mixing)
        updated.radio.llm_bumpers = _chk("radio_llm_bumpers", updated.radio.llm_bumpers)
        if "radio_bumper_every_n_tracks" in form and str(form.get("radio_bumper_every_n_tracks")).strip():
            updated.radio.bumper_every_n_tracks = max(
                1, min(20, int(float(str(form.get("radio_bumper_every_n_tracks")))))
            )
        if "radio_min_artist_repeat_tracks" in form and str(form.get("radio_min_artist_repeat_tracks")).strip():
            updated.radio.min_artist_repeat_tracks = max(
                0, min(50, int(float(str(form.get("radio_min_artist_repeat_tracks")))))
            )
        if "radio_empty_channel_stop_sec" in form and str(form.get("radio_empty_channel_stop_sec")).strip():
            updated.radio.empty_channel_stop_sec = max(
                -1, min(3600, int(float(str(form.get("radio_empty_channel_stop_sec")))))
            )
        if "radio_youtube_seed_ratio" in form and str(form.get("radio_youtube_seed_ratio")).strip():
            updated.radio.youtube_seed_ratio = max(
                0.0, min(1.0, float(str(form.get("radio_youtube_seed_ratio"))))
            )
        if "radio_youtube_seed_queries" in form:
            updated.radio.youtube_seed_queries = _split_csv(str(form.get("radio_youtube_seed_queries") or ""))
        if "radio_genre_filter" in form:
            updated.radio.genre_filter = _split_csv(str(form.get("radio_genre_filter") or ""))
        if "radio_mood_filter" in form:
            updated.radio.mood_filter = _split_csv(str(form.get("radio_mood_filter") or ""))
        if "radio_bpm_min" in form:
            raw_min = str(form.get("radio_bpm_min") or "").strip()
            updated.radio.bpm_min = float(raw_min) if raw_min else None
        if "radio_bpm_max" in form:
            raw_max = str(form.get("radio_bpm_max") or "").strip()
            updated.radio.bpm_max = float(raw_max) if raw_max else None
        if "radio_bumper_topics" in form:
            updated.radio.bumper_topics = _split_csv(str(form.get("radio_bumper_topics") or ""))

        # Economy
        updated.economy.enabled = _chk("economy_enabled", updated.economy.enabled)
        if "economy_uex_base_url" in form and str(form.get("economy_uex_base_url")).strip():
            updated.economy.uex_base_url = str(form.get("economy_uex_base_url")).strip()
        if "economy_sc_trade_base_url" in form and str(form.get("economy_sc_trade_base_url")).strip():
            updated.economy.sc_trade_base_url = str(form.get("economy_sc_trade_base_url")).strip()
        if "economy_sc_wiki_base_url" in form and str(form.get("economy_sc_wiki_base_url")).strip():
            updated.economy.sc_wiki_base_url = str(form.get("economy_sc_wiki_base_url")).strip()
        if "economy_cache_ttl_minutes" in form and str(form.get("economy_cache_ttl_minutes")).strip():
            updated.economy.cache_ttl_minutes = max(
                5, min(1440, int(float(str(form.get("economy_cache_ttl_minutes")))))
            )
        if "economy_ship_list_filename" in form and str(form.get("economy_ship_list_filename")).strip():
            updated.economy.ship_list_filename = str(form.get("economy_ship_list_filename")).strip()
        if "economy_patch_diff_interval_hours" in form and str(form.get("economy_patch_diff_interval_hours")).strip():
            updated.economy.patch_diff_interval_hours = max(
                0.0, min(720.0, float(str(form.get("economy_patch_diff_interval_hours"))))
            )

        # Roast & MCP
        updated.roast.enabled = _chk("roast_enabled", updated.roast.enabled)
        updated.roast.capture_quotes = _chk("roast_capture_quotes", updated.roast.capture_quotes)
        if "roast_style_prompt" in form and str(form.get("roast_style_prompt")).strip():
            updated.roast.style_prompt = str(form.get("roast_style_prompt")).strip()
        if "roast_max_quotes_per_user" in form and str(form.get("roast_max_quotes_per_user")).strip():
            updated.roast.max_quotes_per_user = max(
                10, min(1000, int(float(str(form.get("roast_max_quotes_per_user")))))
            )
        updated.mcp.enabled = _chk("mcp_enabled", updated.mcp.enabled)
        updated.mcp.require_confirmation_for_high_impact = _chk(
            "mcp_require_confirmation_for_high_impact", updated.mcp.require_confirmation_for_high_impact
        )

        # Rights & TeamSpeak Server Groups (supports both `rights_*` and short field names)
        if rights_form:
            updated.rights.default_deny = form.get("rights_default_deny") == "on"
        if "rights_command_overrides" in form:
            updated.rights.command_overrides = _parse_command_overrides_text(
                str(form.get("rights_command_overrides") or "")
            )
        for src_key, attr in (
            ("rights_admin_uids", "admin_uids"),
            ("admin_uids", "admin_uids"),
            ("rights_admin_server_groups", "admin_server_groups"),
            ("admin_server_groups", "admin_server_groups"),
            ("rights_analyst_server_groups", "analyst_server_groups"),
            ("analyst_server_groups", "analyst_server_groups"),
            ("rights_dj_server_groups", "dj_server_groups"),
            ("dj_server_groups", "dj_server_groups"),
            ("rights_member_server_groups", "member_server_groups"),
            ("member_server_groups", "member_server_groups"),
        ):
            if src_key in form:
                setattr(updated.rights, attr, _split_csv(str(form.get(src_key) or "")))
        for src_key, cls_key in (
            ("rights_class_org_groups", "org"),
            ("rights_class_restricted_groups", "restricted"),
            ("rights_class_classified_groups", "classified"),
        ):
            if src_key in form:
                updated.rights.classification_groups[cls_key] = _split_csv(str(form.get(src_key) or ""))

        try:
            validated = AppSettings.model_validate(updated.model_dump())
        except (ValidationError, ValueError) as exc:
            log.warning("Settings validation failed (%s)", type(exc).__name__)
            return HTMLResponse('<div class="flash error">Settings validation failed.</div>', status_code=400)
        ver = runtime.reload_settings(validated)
        return HTMLResponse(f'<div class="flash">Settings saved &amp; hot-reloaded (version {ver}).</div>')

    @app.post("/actions/users/create", response_class=HTMLResponse)
    async def action_user_create(
        username: str = Form(...),
        password: str = Form(...),
        role: str = Form("member"),
        ts_nickname: str = Form(""),
        sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> Response:
        if len(username.strip()) < 2 or len(password) < 8:
            raise HTTPException(status_code=400, detail="Username >= 2 chars and password >= 8 chars required")
        runtime.db.create_user(
            username.strip(),
            password,
            role=role if role in ("member", "dj", "analyst", "admin") else "member",
            ts_nickname=ts_nickname.strip() or None,
            actor_id=sess["user_id"],
            actor_username=sess["username"],
        )
        return RedirectResponse("/settings", status_code=303)

    @app.post("/actions/users/{user_id}/reset-password")
    async def action_user_reset_password(
        user_id: str,
        new_password: str = Form(...),
        sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> Response:
        if len(new_password) < 8:
            raise HTTPException(status_code=400, detail="Password >= 8 chars required")
        try:
            ok = runtime.db.reset_user_password(
                user_id,
                new_password,
                actor_id=sess["user_id"],
                actor_username=sess["username"],
                keep_session_id=sess["session_id"] if user_id == sess["user_id"] else None,
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid password") from None
        if not ok:
            raise HTTPException(status_code=404, detail="User not found")
        return RedirectResponse("/settings", status_code=303)

    @app.post("/actions/users/{user_id}/delete")
    async def action_user_delete(user_id: str, sess: dict[str, Any] = Depends(_require_admin_csrf)) -> Response:
        if user_id == sess["user_id"]:
            raise HTTPException(status_code=400, detail="Cannot delete your own active admin account")
        runtime.db.delete_user(user_id, actor_id=sess["user_id"], actor_username=sess["username"])
        return RedirectResponse("/settings", status_code=303)

    @app.get("/diagnostics", response_class=HTMLResponse)
    async def diagnostics_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        media_status = await runtime.ipc.get_status() if runtime.ipc.connected else None
        llm_health = await runtime.llm.health()
        voice_diag = runtime.voice.diagnostics()
        skills_diag = runtime.skills.diagnostics()
        tidal_diag = await runtime.tidal.check_status_live(
            tidal_token=runtime.secrets.tidal_token,
            tidal_refresh_token=runtime.secrets.tidal_refresh_token,
            quality=runtime.settings.music.tidal_quality,
        )
        return _TEMPLATES.TemplateResponse(
            request,
            "diagnostics.html",
            _ctx(
                request,
                sess,
                "diagnostics",
                media_status=media_status,
                llm_health=llm_health,
                voice_diag=voice_diag,
                skills_diag=skills_diag,
                tidal_diag=tidal_diag,
                secrets_status=runtime.secrets.status_summary(),
            ),
        )

    @app.post("/actions/skills/reload", response_class=HTMLResponse)
    async def action_skills_reload(sess: dict[str, Any] = Depends(_require_admin_csrf)) -> HTMLResponse:
        report = runtime.skills.reload()
        runtime.events.publish(
            "activity",
            {
                "kind": "skills",
                "msg": f"{sess['username']} reloaded {len(report.loaded)} operator skill(s)",
            },
        )
        dropped_note = (
            f" — dropped: {html.escape(', '.join(report.dropped), quote=True)}"
            if report.dropped
            else ""
        )
        return HTMLResponse(
            f'<div class="flash">Reloaded {len(report.loaded)} operator skill(s) '
            f"({len(report.dropped)} dropped){dropped_note}.</div>"
        )

    # ── OCR Ingest JSON API router (owned by moneypenny.ocr_ingest) ──────────
    def _ingest_owner_key(sess: dict[str, Any]) -> str:
        return str(sess.get("user_id") or sess.get("username") or "")

    async def get_current_owner_key(request: Request) -> str:
        sess = _require_user(request)
        await _require_csrf(request, sess)
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("trade", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        return _ingest_owner_key(sess)

    async def _require_csrf_header(request: Request, sess: dict[str, Any]) -> None:
        token = request.headers.get("X-CSRF-Token", "").strip()
        expected = str(sess.get("csrf_token") or "")
        if not token or not expected or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=403, detail="CSRF token invalid or missing")

    async def require_analyst_owner_key(request: Request) -> str:
        sess = _require_user(request)
        await _require_csrf_header(request, sess)
        ident = await _web_identity(sess)
        eff = runtime.rights.effective_role(ident)
        if eff < Role.ANALYST:
            raise HTTPException(status_code=403, detail="Analyst role required")
        return _ingest_owner_key(sess)

    if runtime.ocr_worker is not None:
        ingest_router = create_ingest_router(
            worker=runtime.ocr_worker,
            get_worker=lambda: runtime.ocr_worker,
            uploads_dir=runtime.paths.data_dir / "ingest_uploads",
            get_current_owner_key=get_current_owner_key,
            require_analyst_owner_key=require_analyst_owner_key,
        )
        app.include_router(ingest_router)
    else:
        log.info("OCR ingest router not mounted (worker unavailable)")

    return app
