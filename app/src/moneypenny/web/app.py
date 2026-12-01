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
import hmac
import html
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from moneypenny import __version__
from moneypenny.economy import ORE_CATALOG, REFINERY_METHODS, calculate_refinery, sync_ship_list_to_db
from moneypenny.mcp_server import build_mcp_router
from moneypenny.rag import export_markdown_document
from moneypenny.rights import Identity, Role, link_web_user_to_ts_groups
from moneypenny.runtime import AppRuntime

log = logging.getLogger(__name__)
_WEB_DIR = Path(__file__).parent
_TEMPLATES = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
SESSION_COOKIE = "mp_session"


def _csv_list(raw: Any) -> list[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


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

    # ── Health Probe (Unauthenticated, Minimal Surface) ──────────────────────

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
            }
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
        user = runtime.db.authenticate_user(username, password)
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

    # ── Library & Playlists ──────────────────────────────────────────────────

    @app.get("/library", response_class=HTMLResponse)
    async def library_page(request: Request, q: str = "", sess: dict[str, Any] = Depends(_require_user)) -> Response:
        tracks = runtime.library.search(q, limit=100)
        return _TEMPLATES.TemplateResponse(
            request,
            "library.html",
            _ctx(
                request,
                sess,
                "library",
                query=q,
                tracks=tracks,
                playlists=runtime.db.list_playlists(),
                blacklist=runtime.db.list_blacklist(),
            ),
        )

    @app.post("/actions/library/rescan", response_class=HTMLResponse)
    async def action_rescan(sess: dict[str, Any] = Depends(_require_csrf)) -> HTMLResponse:
        ident = await _web_identity(sess)
        ok, reason = runtime.rights.check_command("play", ident)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        found = runtime.library.scan()
        return HTMLResponse(f'<div class="flash">Scanned {len(found)} local tracks.</div>')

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

    # ── Star Citizen Economy & Hangars ───────────────────────────────────────

    @app.get("/economy", response_class=HTMLResponse)
    async def economy_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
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
        except ValueError as exc:
            log.warning("Invalid refinery request: %s", exc)
            return HTMLResponse(
                '<div class="flash error">Invalid ore, SCU, or refinery method.</div>', status_code=400
            )

    @app.post("/actions/economy/sync-ships", response_class=HTMLResponse)
    async def action_sync_ships(
        markdown_text: str = Form(...),
        _sess: dict[str, Any] = Depends(_require_admin_csrf),
    ) -> HTMLResponse:
        res = sync_ship_list_to_db(runtime.db, markdown_text)
        return HTMLResponse(
            f'<div class="flash">Synced {res["ships"]} ships across {res["owners"]} hangar profiles.</div>'
        )

    # ── Settings, Users & Diagnostics ────────────────────────────────────────

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, sess: dict[str, Any] = Depends(_require_user)) -> Response:
        is_admin = Role.parse(str(sess.get("role", ""))) >= Role.ADMIN
        return _TEMPLATES.TemplateResponse(
            request,
            "settings.html",
            _ctx(
                request,
                sess,
                "settings",
                cfg=runtime.settings,
                secrets_status=runtime.secrets.status_summary(),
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
        updated.bot_nickname = str(form.get("bot_nickname") or updated.bot_nickname).strip()
        updated.default_volume = max(0.0, min(100.0, float(form.get("default_volume") or updated.default_volume)))
        updated.llm.enabled = form.get("llm_enabled") == "on"
        updated.llm.backend = str(form.get("llm_backend") or updated.llm.backend)  # type: ignore[assignment]
        updated.llm.primary_url = str(form.get("llm_primary_url") or updated.llm.primary_url).strip()
        updated.llm.primary_model = str(form.get("llm_primary_model") or updated.llm.primary_model).strip()
        updated.llm.analyst_enabled = form.get("llm_analyst_enabled") == "on"
        updated.llm.analyst_model = str(form.get("llm_analyst_model") or updated.llm.analyst_model).strip()
        updated.llm.embedding_url = str(form.get("llm_embedding_url") or updated.llm.embedding_url).strip()
        updated.llm.embedding_model = str(form.get("llm_embedding_model") or updated.llm.embedding_model).strip()
        updated.llm.rerank_url = str(form.get("llm_rerank_url") or "").strip()
        updated.llm.cache_prompt = form.get("llm_cache_prompt") == "on"
        updated.voice.mode = str(form.get("voice_mode") or updated.voice.mode)  # type: ignore[assignment]
        updated.voice.whisper_url = str(form.get("voice_whisper_url") or updated.voice.whisper_url).strip()
        updated.voice.duck_volume = max(
            0.0, min(100.0, float(form.get("voice_duck_volume") or updated.voice.duck_volume))
        )
        updated.radio.station_name = str(form.get("radio_station_name") or updated.radio.station_name).strip()
        if "radio_enabled_present" in form:
            updated.radio.enabled = form.get("radio_enabled") == "on"
        else:
            updated.radio.enabled = runtime.radio.enabled
        updated.radio.harmonic_mixing = form.get("radio_harmonic_mixing") == "on"
        if "radio_genre_filter" in form:
            updated.radio.genre_filter = _csv_list(form.get("radio_genre_filter"))
        if "radio_mood_filter" in form:
            updated.radio.mood_filter = _csv_list(form.get("radio_mood_filter"))
        if "radio_bpm_min" in form:
            raw_min = str(form.get("radio_bpm_min") or "").strip()
            updated.radio.bpm_min = float(raw_min) if raw_min else None
        if "radio_bpm_max" in form:
            raw_max = str(form.get("radio_bpm_max") or "").strip()
            updated.radio.bpm_max = float(raw_max) if raw_max else None
        if "radio_bumper_topics" in form:
            updated.radio.bumper_topics = _csv_list(form.get("radio_bumper_topics"))
        if "rights_admin_uids" in form:
            updated.rights.admin_uids = _csv_list(form.get("rights_admin_uids"))
        if "rights_admin_server_groups" in form:
            updated.rights.admin_server_groups = _csv_list(form.get("rights_admin_server_groups"))
        if "rights_analyst_server_groups" in form:
            updated.rights.analyst_server_groups = _csv_list(form.get("rights_analyst_server_groups"))
        if "rights_dj_server_groups" in form:
            updated.rights.dj_server_groups = _csv_list(form.get("rights_dj_server_groups"))
        if "rights_member_server_groups" in form:
            updated.rights.member_server_groups = _csv_list(form.get("rights_member_server_groups"))
        if "rights_class_org_groups" in form:
            updated.rights.classification_groups["org"] = _csv_list(form.get("rights_class_org_groups"))
        if "rights_class_restricted_groups" in form:
            updated.rights.classification_groups["restricted"] = _csv_list(
                form.get("rights_class_restricted_groups")
            )
        if "rights_class_classified_groups" in form:
            updated.rights.classification_groups["classified"] = _csv_list(
                form.get("rights_class_classified_groups")
            )
        updated.roast.enabled = form.get("roast_enabled") == "on"
        updated.mcp.enabled = form.get("mcp_enabled") == "on"
        ver = runtime.reload_settings(updated)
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
                secrets_status=runtime.secrets.status_summary(),
            ),
        )

    return app
