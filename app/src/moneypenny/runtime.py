"""Unified Moneypenny v2 `AppRuntime` orchestrating all subsystems and command handlers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import Any

from moneypenny.brain import LlmClient
from moneypenny.config import AppSettings, RuntimePaths, Secrets
from moneypenny.control import BrainDisposer, CommandResult, CommandRouter, ParsedCommand
from moneypenny.db.store import Database
from moneypenny.economy import (
    ORE_CATALOG,
    REFINERY_METHODS,
    EconomyService,
    calculate_refinery,
    find_ore,
    sync_ship_list_to_db,
)
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import LocalLibrary, MusicController, fetch_lyrics
from moneypenny.radio import RadioDirector
from moneypenny.rag import DoctrineStore, FileDropWatcher, export_markdown_document
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.roast import RoastService
from moneypenny.voice import (
    CascadedVoiceEngine,
    DuplexVoiceEngine,
    VoiceEngine,
    voice_command_shape_ok,
)

log = logging.getLogger(__name__)


class EventHub:
    """In-process pub/sub fan-out feeding SSE streams in the operator console."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self.activity_log: deque[dict[str, Any]] = deque(maxlen=100)

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        if event_name == "activity":
            self.activity_log.appendleft({"ts": int(time.time()), **payload})
        for q in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait((event_name, payload))


class AppRuntime:
    def __init__(
        self,
        paths: RuntimePaths,
        secrets: Secrets,
        *,
        db: Database | None = None,
        ipc: MediaIpcClient | None = None,
    ) -> None:
        self.paths = paths
        self.secrets = secrets
        self.db = db or Database(paths.db_path, session_secret=secrets.session_secret)
        self.settings: AppSettings = self.db.get_settings()
        self.events = EventHub()

        self.rights = RightsEvaluator(self.settings.rights)
        self.router = CommandRouter(self.rights)
        self.disposer = BrainDisposer(self.router)

        self.ipc = ipc or MediaIpcClient(paths.media_socket)
        self.ipc.set_handlers(on_event=self._on_ipc_event, on_rx_voice=self._on_rx_voice)

        self.library = LocalLibrary(paths.music_dir)
        self.music = MusicController(self.db, self.ipc, self.library)
        self.llm = LlmClient(self.settings.llm, secrets)
        self.doctrine = DoctrineStore(paths.doctrine_dir, self.db, self.rights, self.settings.rag, self.llm)
        self.economy = EconomyService(self.db, self.settings.economy, secrets)
        self.roast = RoastService(self.db, self.settings.roast, self.llm)
        self.voice: VoiceEngine = self._build_voice_engine()
        self.radio = RadioDirector(
            self.db,
            self.library,
            self.music,
            self.settings.radio,
            speak_callback=self._speak_via_active_voice,
        )
        self.file_drop = FileDropWatcher(
            paths.ts_files_dir,
            self.db,
            self.doctrine,
            paths.music_dir,
            ship_list_filename=self.settings.economy.ship_list_filename,
            on_ship_list=lambda text: sync_ship_list_to_db(self.db, text),
        )

        self.music.on_change(self._broadcast_player_state)
        self.music.on_idle(self.radio.on_player_idle)
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._register_all_commands()

    async def _speak_via_active_voice(self, text: str) -> bool:
        return await self.voice.speak(text)

    def _build_voice_engine(self) -> VoiceEngine:
        if self.settings.voice.mode == "duplex":
            return DuplexVoiceEngine(self.settings.voice, self.ipc)
        return CascadedVoiceEngine(self.settings.voice, self.ipc, self._on_voice_utterance)

    def reload_settings(self, new_settings: AppSettings) -> int:
        prev_voice = self.settings.voice
        version = self.db.save_settings(new_settings)
        self.settings = new_settings
        self.rights.settings = new_settings.rights
        self.llm.settings = new_settings.llm
        self.doctrine.settings = new_settings.rag
        self.economy.settings = new_settings.economy
        self.roast.settings = new_settings.roast
        self.radio.settings = new_settings.radio
        self.radio.enabled = new_settings.radio.enabled

        voice_rebuild_keys = (
            "mode",
            "whisper_url",
            "piper_model_path",
            "silero_vad_path",
            "duplex_ws_url",
            "vad_threshold",
        )
        if any(getattr(new_settings.voice, k) != getattr(prev_voice, k) for k in voice_rebuild_keys):
            old_voice = self.voice
            self.voice = self._build_voice_engine()
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(old_voice.close())
        else:
            self.voice.settings = new_settings.voice

        self.events.publish("activity", {"kind": "settings", "msg": f"Settings updated (v{version})"})
        return version

    async def start(self) -> None:
        self.library.scan()
        self.ipc.start()
        if self.settings.rag.auto_watch_file_drop and self.paths.ts_files_dir:
            self._bg_tasks.append(asyncio.create_task(self._file_drop_loop(), name="file-drop"))

    async def stop(self) -> None:
        for task in self._bg_tasks:
            task.cancel()
        self._bg_tasks.clear()
        await self.ipc.stop()
        await self.voice.close()
        await self.llm.close()
        await self.economy.close()
        self.db.close()

    async def _file_drop_loop(self) -> None:
        while True:
            try:
                items = await self.file_drop.poll_once()
                for item in items:
                    self.events.publish(
                        "activity",
                        {"kind": "file_drop", "msg": f"Ingested {item['kind']}: {item['name']}"},
                    )
            except Exception as exc:
                log.warning("file-drop poll failed: %s", exc)
            await asyncio.sleep(15.0)

    def _broadcast_player_state(self) -> None:
        self.events.publish("player", self.music.snapshot())

    # ── IPC & Voice Event Handling ───────────────────────────────────────────

    async def _on_ipc_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("event")
        if etype == "player_track_ended":
            await self.music.handle_track_ended(str(ev.get("track_id") or ""))
        elif etype == "player_track_error":
            self.events.publish(
                "activity",
                {"kind": "error", "msg": f"Playback error: {ev.get('error')}"},
            )
            await self.music.handle_track_ended(str(ev.get("track_id") or ""))
        elif etype in ("ts_chat", "ts_poke"):
            invoker_id = int(ev.get("invoker_id", 0))
            invoker_uid = str(ev.get("invoker_uid") or "")
            invoker_name = str(ev.get("invoker_name") or "Unknown")
            groups = tuple(str(g) for g in (ev.get("invoker_groups") or []))
            body = str(ev.get("body") or "").strip()
            source = "ts_poke" if etype == "ts_poke" else "ts_chat"
            ident = Identity(
                source=source,
                uid=invoker_uid,
                name=invoker_name,
                client_id=invoker_id,
                server_groups=groups,
            )
            self.events.publish("activity", {"kind": source, "msg": f"{invoker_name}: {body[:160]}"})
            res = await self.router.dispatch_text(body, ident)
            if res is not None:
                target = "client" if etype == "ts_poke" else "channel"
                await self.ipc.send_chat(res.reply, target=target, target_id=invoker_id)
                self.events.publish("activity", {"kind": "reply", "msg": f"-> {res.reply[:160]}"})
            elif etype == "ts_chat":
                self.roast.maybe_capture(invoker_uid, invoker_name, body)
        elif etype in ("ts_connected", "ts_disconnected", "ts_client_enter", "ts_client_leave"):
            self.events.publish("activity", {"kind": etype, "msg": str(ev)})

    async def _on_rx_voice(self, speaker_id: int, dtx: bool, pcm_16k: bytes) -> None:
        await self.voice.push_rx_pcm(speaker_id, dtx, pcm_16k)

    async def _on_voice_utterance(self, speaker_id: int, payload: str) -> str | None:
        accepted, det_cmd = voice_command_shape_ok(payload)
        if not accepted:
            return None

        # Enrich speaker identity from live TS client list when available
        clients = await self.ipc.list_clients()
        matched = next((c for c in clients if int(c.get("id", -1)) == speaker_id), None)
        ident = Identity(
            source="ts_voice",
            uid=str(matched.get("uid") or f"clid:{speaker_id}") if matched else f"clid:{speaker_id}",
            name=str(matched.get("nickname") or f"Speaker#{speaker_id}") if matched else f"Speaker#{speaker_id}",
            client_id=speaker_id,
            server_groups=tuple(matched.get("server_groups") or ()) if matched else (),
        )
        cmd_text = det_cmd if det_cmd else f"!ask {payload}"
        res = await self.router.dispatch_text(cmd_text, ident)
        if res is None:
            return None
        self.events.publish(
            "activity", {"kind": "voice", "msg": f"{ident.name} (voice): {payload} -> {res.reply[:120]}"}
        )
        await self.ipc.send_chat(res.reply, target="channel")
        return res.reply

    # ── Deterministic Command Handlers ───────────────────────────────────────

    def _register_all_commands(self) -> None:
        self.router.register("help", self._cmd_help)
        self.router.register("status", self._cmd_status)
        self.router.register("play", self._cmd_play)
        self.router.register("add", self._cmd_add)
        self.router.register("skip", self._cmd_skip)
        self.router.register("stop", self._cmd_stop)
        self.router.register("pause", self._cmd_pause)
        self.router.register("resume", self._cmd_resume)
        self.router.register("seek", self._cmd_seek)
        self.router.register("vol", self._cmd_vol)
        self.router.register("queue", self._cmd_queue)
        self.router.register("np", self._cmd_np)
        self.router.register("playlist", self._cmd_playlist)
        self.router.register("playlists", self._cmd_playlist)
        self.router.register("rate", self._cmd_rate)
        self.router.register("blacklist", self._cmd_blacklist)
        self.router.register("lyrics", self._cmd_lyrics)
        self.router.register("radio", self._cmd_radio)
        self.router.register("ask", self._cmd_ask)
        self.router.register("analyst", self._cmd_analyst)
        self.router.register("newchat", self._cmd_newchat)
        self.router.register("doctrine", self._cmd_doctrine)
        self.router.register("export", self._cmd_export)
        self.router.register("remember", self._cmd_remember)
        self.router.register("recall", self._cmd_recall)
        self.router.register("kg", self._cmd_kg)
        self.router.register("diary", self._cmd_diary)
        self.router.register("follow", self._cmd_follow)
        self.router.register("move", self._cmd_move)
        self.router.register("moveclient", self._cmd_moveclient)
        self.router.register("moveall", self._cmd_moveall)
        self.router.register("kick", self._cmd_kick)
        self.router.register("poke", self._cmd_poke)
        self.router.register("mine", self._cmd_mine)
        self.router.register("refine", self._cmd_refine)
        self.router.register("craft", self._cmd_workorder)
        self.router.register("workorder", self._cmd_workorder)
        self.router.register("trade", self._cmd_trade)
        self.router.register("ships", self._cmd_ships)
        self.router.register("hangar", self._cmd_ships)
        self.router.register("roast", self._cmd_roast)
        self.router.register("roastoptout", self._cmd_roast_optout)
        self.router.register("voice", self._cmd_voice)

    async def _cmd_help(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        cmds = ", ".join(f"!{c}" for c in self.router.registered_commands)
        return CommandResult(True, f"Moneypenny v2 commands: {cmds}")

    async def _cmd_status(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        now_p = self.music.current.title if self.music.current else "Idle"
        ts_state = "connected" if self.ipc.ts_connected else "disconnected"
        ipc_state = "linked" if self.ipc.connected else "offline"
        radio_state = "ON" if self.radio.enabled else "off"
        return CommandResult(
            True,
            f"Moneypenny v2 | IPC: {ipc_state} | TS: {ts_state} | Opus: {self.ipc.native_opus} "
            f"| Now: {now_p} | Queue: {len(self.music.queue)} | Radio: {radio_state} "
            f"| Voice: {self.settings.voice.mode}",
        )

    async def _cmd_play(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!play <track, YouTube query, or URL>`")
        track = await self.music.resolve_query(
            cmd.raw_args, requested_by=ident.name, tidal_token=self.secrets.tidal_token
        )
        if track is None:
            return CommandResult(False, f"Could not resolve playable track for `{cmd.raw_args}`.")
        ok, msg = await self.music.enqueue(track, play_now=True)
        return CommandResult(ok, msg)

    async def _cmd_add(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!add <track, YouTube query, or URL>`")
        track = await self.music.resolve_query(
            cmd.raw_args, requested_by=ident.name, tidal_token=self.secrets.tidal_token
        )
        if track is None:
            return CommandResult(False, f"Could not resolve playable track for `{cmd.raw_args}`.")
        ok, msg = await self.music.enqueue(track, play_now=False)
        return CommandResult(ok, msg)

    async def _cmd_skip(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        nxt = await self.music.play_next()
        if nxt:
            return CommandResult(True, f"Skipped -> Now playing: **{nxt.title}**")
        return CommandResult(True, "Skipped. Queue is now empty.")

    async def _cmd_stop(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        await self.music.stop()
        await self.voice.interrupt()
        return CommandResult(True, "Playback stopped and queue cleared.")

    async def _cmd_pause(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if await self.music.pause():
            return CommandResult(True, "Playback paused.")
        return CommandResult(False, "Nothing is currently playing.")

    async def _cmd_resume(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if await self.music.resume():
            return CommandResult(True, "Playback resumed.")
        return CommandResult(False, "Nothing is paused.")

    async def _cmd_seek(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!seek <seconds>`")
        try:
            sec = float(cmd.args[0])
        except ValueError:
            return CommandResult(False, "Seek position must be a number of seconds.")
        if await self.music.seek(sec):
            return CommandResult(True, f"Seeked to {sec:.1f}s.")
        return CommandResult(False, "Nothing is currently playing.")

    async def _cmd_vol(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(True, f"Current volume: {int(self.music.volume)}%")
        try:
            val = float(cmd.args[0].rstrip("%"))
        except ValueError:
            return CommandResult(False, "Usage: `!vol <0-100>`")
        new_vol = await self.music.set_volume(val)
        return CommandResult(True, f"Volume set to {int(new_vol)}%.")

    async def _cmd_queue(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not self.music.queue:
            return CommandResult(True, "Queue is empty.")
        lines = [
            f"{i + 1}. {t.title}" + (f" — {t.artist}" if t.artist else "")
            for i, t in enumerate(list(self.music.queue)[:10])
        ]
        return CommandResult(True, "Up next:\n" + "\n".join(lines))

    async def _cmd_np(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        cur = self.music.current
        if not cur:
            return CommandResult(True, "Nothing is currently playing.")
        state = " (paused)" if self.music.paused else ""
        return CommandResult(
            True,
            f"Now playing{state}: **{cur.title}**" + (f" — {cur.artist}" if cur.artist else "") + f" [{cur.platform}]",
        )

    async def _cmd_playlist(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args or cmd.args[0].lower() == "list":
            pls = self.db.list_playlists()
            if not pls:
                return CommandResult(True, "No saved playlists yet. Create one with `!playlist create <name>`.")
            lines = [f"- **{p['name']}** ({p['track_count']} tracks)" for p in pls]
            return CommandResult(True, "Playlists:\n" + "\n".join(lines))
        sub = cmd.args[0].lower()
        if sub == "create" and len(cmd.args) >= 2:
            name = " ".join(cmd.args[1:])
            self.db.create_playlist(name, created_by=ident.name)
            return CommandResult(True, f"Created playlist `{name}`.")
        if sub == "play" and len(cmd.args) >= 2:
            if self.rights.effective_role(ident) < Role.DJ:
                return CommandResult(False, "Denied: `!playlist play` requires role `dj`.")
            name = " ".join(cmd.args[1:]).lower()
            pl = next((p for p in self.db.list_playlists() if p["name"].lower() == name), None)
            if not pl:
                return CommandResult(False, f"Playlist `{name}` not found.")
            tracks = self.db.get_playlist_tracks(int(pl["id"]))
            if not tracks:
                return CommandResult(False, f"Playlist `{pl['name']}` is empty.")
            from moneypenny.music import Track

            for idx, row in enumerate(tracks):
                t = Track(
                    track_key=row["track_key"],
                    platform=row["platform"],
                    source=row["source"],
                    title=row["title"],
                    artist=row["artist"],
                    requested_by=ident.name,
                )
                await self.music.enqueue(t, play_now=(idx == 0 and self.music.current is None))
            return CommandResult(True, f"Loaded {len(tracks)} tracks from `{pl['name']}`.")
        return CommandResult(False, "Usage: `!playlist [list | create <name> | play <name>]`")

    async def _cmd_rate(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not self.music.current:
            return CommandResult(False, "No track is currently playing to rate.")
        if not cmd.args or not cmd.args[0].isdigit():
            return CommandResult(False, "Usage: `!rate <1-5>`")
        stars = max(1, min(5, int(cmd.args[0])))
        avg, cnt = self.db.rate_track(self.music.current.track_key, ident.uid or ident.name, stars)
        return CommandResult(
            True,
            f"Rated **{self.music.current.title}** {stars}/5 (avg {avg:.1f} from {cnt} votes).",
        )

    async def _cmd_blacklist(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if cmd.args and cmd.args[0].lower() == "list":
            rows = self.db.list_blacklist()
            if not rows:
                return CommandResult(True, "Blacklist is empty.")
            return CommandResult(True, "\n".join(f"- {r['name'] or r['track_key']}" for r in rows[:15]))
        cur = self.music.current
        if not cur:
            return CommandResult(False, "Nothing playing to blacklist (or use `!blacklist list`).")
        reason = cmd.raw_args or "Blacklisted by operator"
        self.db.blacklist_add(
            cur.track_key,
            platform=cur.platform,
            name=cur.title,
            artist=cur.artist,
            reason=reason,
            created_by=ident.name,
        )
        await self.music.play_next()
        return CommandResult(True, f"Blacklisted and skipped **{cur.title}**.")

    async def _cmd_lyrics(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if cmd.raw_args:
            title, artist = cmd.raw_args, ""
        elif self.music.current:
            title, artist = self.music.current.title, self.music.current.artist
        else:
            return CommandResult(False, "Usage: `!lyrics <song title>` (or play a track first).")
        text = await fetch_lyrics(title, artist)
        if not text:
            return CommandResult(False, f"No lyrics found for `{title}`.")
        return CommandResult(True, text[:1800])

    async def _cmd_radio(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        arg = cmd.args[0].lower() if cmd.args else "status"
        if arg in ("on", "start"):
            updated = self.settings.model_copy(deep=True)
            updated.radio.enabled = True
            self.reload_settings(updated)
            if self.music.current is None:
                await self.radio.on_player_idle()
            return CommandResult(True, f"Radio ON ({self.settings.radio.station_name}).")
        if arg in ("off", "stop"):
            updated = self.settings.model_copy(deep=True)
            updated.radio.enabled = False
            self.reload_settings(updated)
            return CommandResult(True, "Radio OFF.")
        st = self.radio.status()
        return CommandResult(
            True,
            f"Radio: {'ON' if st['enabled'] else 'off'} | Station: {st['station_name']} "
            f"| Library: {st['library_count']} tracks | Harmonic: {st['harmonic_mixing']}",
        )

    async def _cmd_ask(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        return await self._run_ai_turn(cmd.raw_args, ident, analyst=False)

    async def _cmd_analyst(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        return await self._run_ai_turn(cmd.raw_args, ident, analyst=True)

    async def _run_ai_turn(self, raw_prompt: str, ident: Identity, *, analyst: bool) -> CommandResult:
        if not raw_prompt.strip():
            return CommandResult(False, "Provide a question after `!ask` or `!analyst`.")
        fresh = "--fresh" in raw_prompt
        prompt = raw_prompt.replace("--fresh", "").strip()

        context: list[str] = []
        if self.settings.rag.enabled:
            hits = await self.doctrine.search(prompt, ident)
            for h in hits:
                p = h.payload
                context.append(f"[Doctrine: {p['source']} ({p['classification']}) — {p['heading']}]\n{p['content']}")
        mems = self.db.search_user_memory(ident.uid or ident.name, prompt, limit=3)
        if mems:
            context.append("User memory:\n" + "\n".join(f"- {m['fact']}" for m in mems))
        kgs = self.db.search_kg_facts(prompt, limit=3)
        if kgs:
            context.append("Org knowledge graph:\n" + "\n".join(f"- {k['subject']}: {k['fact']}" for k in kgs))

        reply = await self.llm.chat(
            prompt,
            session_key=f"{ident.uid or ident.name}:{'analyst' if analyst else 'chat'}",
            context_blocks=context,
            analyst=analyst,
            fresh=fresh,
        )
        return CommandResult(True, reply, speak=True)

    async def _cmd_newchat(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        key = ident.uid or ident.name
        self.llm.memory.reset(f"{key}:chat")
        self.llm.memory.reset(f"{key}:analyst")
        return CommandResult(True, "Conversation history cleared.")

    async def _cmd_doctrine(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            docs = self.db.list_doctrine_docs(self.rights.allowed_classifications(ident))
            if not docs:
                return CommandResult(True, "No accessible doctrine documents indexed.")
            lines = [f"- `{d['source']}` [{d['classification']}] ({d['chunks']} chunks)" for d in docs[:15]]
            return CommandResult(True, "Accessible doctrine:\n" + "\n".join(lines))
        if cmd.args[0].lower() == "reindex":
            if self.rights.effective_role(ident) < Role.ADMIN:
                return CommandResult(False, "Denied: `!doctrine reindex` requires role `admin`.")
            stats = await self.doctrine.reindex_all()
            return CommandResult(True, f"Reindexed {stats['docs']} doctrine docs ({stats['chunks']} chunks).")
        hits = await self.doctrine.search(cmd.raw_args, ident, top_k=4)
        if not hits:
            return CommandResult(True, f"No accessible doctrine matches for `{cmd.raw_args}`.")
        lines = [f"- **{h.payload['source']}** ({h.payload['heading']}): {h.payload['content'][:220]}..." for h in hits]
        return CommandResult(True, "\n".join(lines))

    async def _cmd_export(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            return CommandResult(False, "Usage: `!export <pdf|docx> <doctrine_file.md>`")
        fmt = cmd.args[0].lower()
        doc_name = cmd.args[1]
        docs = {d["source"]: d for d in self.db.list_doctrine_docs(self.rights.allowed_classifications(ident))}
        if doc_name not in docs:
            return CommandResult(False, f"Document `{doc_name}` not found or outside your clearance.")
        path = self.doctrine.safe_path(doc_name)
        if not path or not path.is_file():
            return CommandResult(False, "Source markdown file missing on disk.")
        try:
            out = await export_markdown_document(
                path.read_text(encoding="utf-8"),
                stem=path.stem,
                fmt=fmt,
                exports_dir=self.paths.exports_dir,
            )
            return CommandResult(True, f"Exported `{out.name}` to exports directory.")
        except Exception as exc:
            return CommandResult(False, f"Export failed: {exc}")

    async def _cmd_remember(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!remember <fact>`")
        vecs = await self.llm.embed([cmd.raw_args])
        self.db.add_user_memory(ident.uid or ident.name, cmd.raw_args, embedding=vecs[0] if vecs else None)
        return CommandResult(True, "Noted and stored in your personal memory.")

    async def _cmd_recall(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        vecs = await self.llm.embed([cmd.raw_args]) if cmd.raw_args else None
        rows = self.db.search_user_memory(
            ident.uid or ident.name,
            cmd.raw_args,
            query_embedding=vecs[0] if vecs else None,
            limit=8,
        )
        if not rows:
            return CommandResult(True, "No matching memories found.")
        return CommandResult(True, "\n".join(f"- {r['fact']}" for r in rows))

    async def _cmd_kg(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            rows = self.db.search_kg_facts("", limit=8)
            if not rows:
                return CommandResult(True, "Knowledge graph is empty.")
            return CommandResult(True, "\n".join(f"- **{r['subject']}**: {r['fact']}" for r in rows))
        if cmd.args[0].lower() == "add" and len(cmd.args) >= 3:
            subject = cmd.args[1]
            fact = " ".join(cmd.args[2:])
            vecs = await self.llm.embed([f"{subject}: {fact}"])
            self.db.add_kg_fact(subject, fact, created_by_uid=ident.uid, embedding=vecs[0] if vecs else None)
            return CommandResult(True, f"Recorded KG fact under **{subject}**.")
        vecs = await self.llm.embed([cmd.raw_args])
        rows = self.db.search_kg_facts(cmd.raw_args, query_embedding=vecs[0] if vecs else None, limit=8)
        if not rows:
            return CommandResult(True, f"No KG facts matching `{cmd.raw_args}`.")
        return CommandResult(True, "\n".join(f"- **{r['subject']}**: {r['fact']}" for r in rows))

    async def _cmd_diary(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!diary <entry>`")
        vecs = await self.llm.embed([cmd.raw_args])
        self.db.add_kg_fact(
            "OpsDiary",
            cmd.raw_args,
            diary=ident.name,
            created_by_uid=ident.uid,
            embedding=vecs[0] if vecs else None,
        )
        return CommandResult(True, "Logged entry in Ops Diary.")

    async def _cmd_follow(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        clients = await self.ipc.list_clients()
        invoker = next((c for c in clients if int(c.get("id", -1)) == ident.client_id), None)
        if not invoker or not invoker.get("channel_id"):
            return CommandResult(False, "Could not locate your current TeamSpeak channel.")
        cid = int(invoker["channel_id"])
        if cid == self.ipc.ts_channel_id:
            return CommandResult(True, "Already in your channel.")
        await self.ipc.join_channel(channel_id=cid)
        return CommandResult(True, f"Moved to channel #{cid}.")

    async def _cmd_move(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!move <channel name or id>`")
        if cmd.raw_args.isdigit():
            await self.ipc.join_channel(channel_id=int(cmd.raw_args))
        else:
            await self.ipc.join_channel(channel_name=cmd.raw_args)
        return CommandResult(True, f"Joining channel `{cmd.raw_args}`.")

    async def _cmd_moveclient(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            return CommandResult(False, "Usage: `!moveclient <nickname> <channel_id>`")
        nick, cid_raw = cmd.args[0], cmd.args[1]
        if not cid_raw.isdigit():
            return CommandResult(False, "Target channel must be a numeric channel id.")
        clients = await self.ipc.list_clients()
        target = next((c for c in clients if str(c.get("nickname", "")).lower() == nick.lower()), None)
        if not target:
            return CommandResult(False, f"Client `{nick}` not found.")
        await self.ipc.move_client(int(target["id"]), int(cid_raw))
        return CommandResult(True, f"Moved {target['nickname']} to channel #{cid_raw}.")

    async def _cmd_moveall(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args or not cmd.args[0].isdigit():
            return CommandResult(False, "Usage: `!moveall <target_channel_id>`")
        target_cid = int(cmd.args[0])
        clients = await self.ipc.list_clients()
        moved = 0
        for c in clients:
            if (
                int(c.get("client_type", 0)) == 0
                and int(c.get("id", 0)) != self.ipc.ts_client_id
                and int(c.get("channel_id", 0)) != target_cid
            ):
                await self.ipc.move_client(int(c["id"]), target_cid)
                moved += 1
        return CommandResult(True, f"Moved {moved} users to channel #{target_cid}.")

    async def _cmd_kick(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!kick <nickname> [reason]`")
        nick = cmd.args[0]
        reason = " ".join(cmd.args[1:]) or "Kicked by Colonel Moneypenny"
        clients = await self.ipc.list_clients()
        target = next((c for c in clients if str(c.get("nickname", "")).lower() == nick.lower()), None)
        if not target:
            return CommandResult(False, f"Client `{nick}` not found.")
        await self.ipc.kick_client(int(target["id"]), reason)
        return CommandResult(True, f"Kicked {target['nickname']}.")

    async def _cmd_poke(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            return CommandResult(False, "Usage: `!poke <nickname> <message>`")
        nick = cmd.args[0]
        msg = " ".join(cmd.args[1:])
        clients = await self.ipc.list_clients()
        target = next((c for c in clients if str(c.get("nickname", "")).lower() == nick.lower()), None)
        if not target:
            return CommandResult(False, f"Client `{nick}` not found.")
        await self.ipc.send_chat(msg, target="poke", target_id=int(target["id"]))
        return CommandResult(True, f"Poked {target['nickname']}.")

    async def _cmd_mine(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            top = ", ".join(f"{o.name} ({o.base_value_auec_per_scu:,} aUEC)" for o in ORE_CATALOG[:8])
            return CommandResult(True, f"Top ores ({len(ORE_CATALOG)} total): {top}")
        ore = find_ore(cmd.raw_args)
        if not ore:
            return CommandResult(False, f"Ore `{cmd.raw_args}` not found in 38-ore catalog.")
        return CommandResult(
            True,
            f"**{ore.name}** ({ore.code}, Tier {ore.tier}) — "
            f"Baseline refined: {ore.base_value_auec_per_scu:,} aUEC/SCU.",
        )

    async def _cmd_refine(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            methods = ", ".join(REFINERY_METHODS.keys())
            return CommandResult(False, f"Usage: `!refine <ore> <scu> [method: {methods}]`")
        try:
            scu = float(cmd.args[1])
            method = cmd.args[2] if len(cmd.args) >= 3 else "dinyx"
            r = calculate_refinery(cmd.args[0], scu, method)
        except ValueError as exc:
            return CommandResult(False, str(exc))
        return CommandResult(
            True,
            f"**{r['ore']}** ({r['input_scu']} SCU via {r['method']}): "
            f"{r['refined_scu']} SCU refined ({r['yield_pct']}%) | Fee: {r['refinery_fee_auec']:,} aUEC | "
            f"Net: {r['net_profit_auec']:,} aUEC (+{r['refining_gain_auec']:,} vs raw) | "
            f"Time: {r['duration_minutes']} min",
            data=r,
        )

    async def _cmd_workorder(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args or cmd.args[0].lower() == "list":
            orders = self.db.list_work_orders(limit=10)
            if not orders:
                return CommandResult(True, "No active work orders.")
            lines = [f"#{o['id']}: {o['qty']}x {o['item_name']} (by {o['created_by'] or 'org'})" for o in orders]
            return CommandResult(True, "Work orders:\n" + "\n".join(lines))
        qty = 1
        item_parts = cmd.args
        if cmd.args[-1].isdigit() and len(cmd.args) >= 2:
            qty = max(1, int(cmd.args[-1]))
            item_parts = cmd.args[:-1]
        item = " ".join(item_parts)
        wo_id = self.db.create_work_order(item, qty, [{"item": item, "qty": qty}], created_by=ident.name)
        return CommandResult(True, f"Created Work Order #{wo_id}: {qty}x {item}.")

    async def _cmd_trade(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!trade <commodity>`")
        res = await self.economy.lookup_trade_commodity(cmd.raw_args)
        prices = res.get("prices") or []
        if not prices:
            return CommandResult(False, f"No trade price data found for `{cmd.raw_args}`.")
        lines = [
            f"- {p.get('terminal_name', 'Terminal')}: sell {p.get('price_sell', '?')} / buy {p.get('price_buy', '-')}"
            for p in prices[:5]
        ]
        return CommandResult(True, f"Trade prices for **{res['commodity']}** ({res['source']}):\n" + "\n".join(lines))

    async def _cmd_ships(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        rows = self.db.list_fleet(cmd.raw_args or None)
        if not rows:
            return CommandResult(True, f"No org ships matching `{cmd.raw_args or 'all'}`.")
        lines = [
            f"- **{r['owner_name']}**: {r['qty']}x {r['ship_name']}" + (f" ({r['notes']})" if r["notes"] else "")
            for r in rows[:15]
        ]
        return CommandResult(True, "\n".join(lines))

    async def _cmd_roast(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        reply = await self.roast.roast_target(cmd.raw_args)
        return CommandResult(True, reply, speak=True)

    async def _cmd_roast_optout(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        opt_out = not (cmd.args and cmd.args[0].lower() in ("in", "off", "false"))
        self.db.set_roast_optout(ident.uid or ident.name, opt_out)
        return CommandResult(
            True,
            "You have opted out of roasts." if opt_out else "You have opted back in to roasts.",
        )

    async def _cmd_voice(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if cmd.args and cmd.args[0].lower() in ("off", "cascaded", "duplex"):
            mode = cmd.args[0].lower()
            updated = self.settings.model_copy(deep=True)
            updated.voice.mode = mode  # type: ignore[assignment]
            self.reload_settings(updated)
            return CommandResult(True, f"Voice mode set to `{mode}`.")
        diag = self.voice.diagnostics()
        return CommandResult(
            True,
            f"Voice mode: {diag['mode']} | Engine: {diag['engine']} | "
            f"Piper: {diag.get('piper_loaded')} | Silero ONNX: {diag.get('silero_onnx_loaded')}",
        )
