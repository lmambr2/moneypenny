"""Unified Moneypenny v2 `AppRuntime` orchestrating all subsystems and command handlers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse

from moneypenny.brain import LlmClient
from moneypenny.config import AppSettings, RuntimePaths, Secrets
from moneypenny.control import (
    LLM_SAFE_COMMANDS,
    BrainDisposer,
    CommandResult,
    CommandRouter,
    ParsedCommand,
)
from moneypenny.db.store import Database
from moneypenny.economy import (
    ORE_CATALOG,
    REFINERY_METHODS,
    EconomyService,
    calculate_refinery,
    find_ore,
    plan_wing_composition,
    sync_ship_list_to_db,
)
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.music import (
    LocalLibrary,
    MusicController,
    TidalSessionManager,
    Track,
    fetch_lyrics,
    format_now_playing_line,
    parse_tidal_ref,
    resolve_spotify_collection,
    resolve_tidal_collection,
    unwrap_chat_url,
)
from moneypenny.ocr_ingest import (
    DEFAULT_SC_COMMODITIES,
    DEFAULT_SC_TERMINALS,
    MAX_SCREENSHOT_BYTES,
    CanonicalDictionaries,
    OcrIngestWorker,
    VisionOcrConfig,
    VisionOcrRunner,
)
from moneypenny.ops import OpsScribe, TsHudSynchronizer, is_afk_channel_name, pick_autofollow_target
from moneypenny.radio import RadioDirector
from moneypenny.rag import (
    DoctrineStore,
    FileDropWatcher,
    export_markdown_document,
    wait_for_fs_change,
)
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.roast import RoastService
from moneypenny.skills import OperatorSkill, SkillRegistry
from moneypenny.tidal import is_tidal_url_or_ref
from moneypenny.valheim import ValheimModService
from moneypenny.voice import (
    CascadedVoiceEngine,
    DuplexVoiceEngine,
    SidecarReply,
    VoiceEngine,
    clean_for_speech,
    voice_command_shape_ok,
)

log = logging.getLogger(__name__)

_VOICE_SIDECAR_SYSTEM_PROMPT = (
    "You are answering a live TeamSpeak voice query via the sidecar. "
    "Use any provided org context or tools to answer accurately. "
    "Respond in 1 to 2 short spoken British English sentences. "
    "Do not use markdown, bullet lists, filenames, or !commands."
)

_BAN_DURATION_RE = re.compile(
    r"^(\d+)\s*(s|sec|secs|m|min|mins|h|hr|hrs|d|day|days|w|wk|wks)$",
    re.IGNORECASE,
)
_DURATION_MULTIPLIERS: dict[str, int] = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
}


def parse_ban_duration(token: str) -> int | None:
    """Parse a ban duration token (`15m`, `2h`, `7d`, `perm`, `0`, or seconds). Returns None for non-durations."""
    s = token.strip().lower()
    if not s:
        return None
    if s in ("0", "perm", "permanent", "forever"):
        return 0
    if s.isdigit():
        return int(s)
    m = _BAN_DURATION_RE.match(s)
    if not m:
        return None
    return int(m.group(1)) * _DURATION_MULTIPLIERS[m.group(2).lower()]


def format_ban_duration(seconds: int) -> str:
    """Render a ban duration in seconds as human-readable text."""
    if seconds <= 0:
        return "permanently"
    if seconds % 604800 == 0:
        return f"for {seconds // 604800}w"
    if seconds % 86400 == 0:
        return f"for {seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"for {seconds // 3600}h"
    if seconds % 60 == 0:
        return f"for {seconds // 60}m"
    return f"for {seconds}s"


def resolve_ts_client_target(
    clients: list[dict[str, Any]],
    query: str,
    *,
    self_client_id: int = 0,
    exclude_self: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve an online human TeamSpeak client by clid, uid, or exact/prefix/substring nickname."""
    q = query.strip()
    if not q:
        return None, "Target client nickname, `#id`, or UID is required."
    humans = [c for c in clients if int(c.get("client_type", 0)) == 0]
    q_low = q.lower()
    q_id = q[5:].strip() if q_low.startswith("clid:") else q.lstrip("#")

    if exclude_self and self_client_id > 0:
        self_rows = [c for c in humans if int(c.get("id", 0)) == self_client_id]
        pool = [c for c in humans if int(c.get("id", 0)) != self_client_id]
        if q_id.isdigit() and int(q_id) == self_client_id:
            return None, "Refusing to target Moneypenny herself."
        other_hit = any(
            str(c.get("uid") or "") == q or q_low in str(c.get("nickname") or "").lower() for c in pool
        )
        self_hit = any(
            str(c.get("uid") or "") == q or q_low in str(c.get("nickname") or "").lower() for c in self_rows
        )
        if self_hit and not other_hit:
            return None, "Refusing to target Moneypenny herself."
    else:
        pool = humans

    if q_id.isdigit():
        target_id = int(q_id)
        for c in pool:
            if int(c.get("id", -1)) == target_id:
                return c, ""

    for c in pool:
        if str(c.get("uid") or "") == q:
            return c, ""

    def _pick(matches: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str] | None:
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            sample = ", ".join(f"{m.get('nickname', '?')} (#{m.get('id', '?')})" for m in matches[:6])
            return None, f"Ambiguous client `{q}` matches: {sample}."
        return None

    for matcher in (
        lambda c: str(c.get("nickname") or "") == q,
        lambda c: str(c.get("nickname") or "").lower() == q_low,
        lambda c: str(c.get("nickname") or "").lower().startswith(q_low),
        lambda c: q_low in str(c.get("nickname") or "").lower(),
    ):
        res = _pick([c for c in pool if matcher(c)])
        if res is not None:
            return res

    return None, f"Client `{q}` not found online."


def resolve_ts_channel_target(
    channels: list[dict[str, Any]],
    query: str,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve a TeamSpeak channel by `#id`, numeric id, or exact/prefix/substring name."""
    q = query.strip()
    if not q:
        return None, "Target channel name or numeric id is required."
    q_id = q.lstrip("#")
    if q_id.isdigit():
        cid = int(q_id)
        for ch in channels:
            if int(ch.get("id", -1)) == cid:
                return ch, ""
        if not channels:
            return {"id": cid, "name": f"#{cid}"}, ""
        return None, f"Channel #{cid} not found."

    q_low = q.lower()

    def _pick(matches: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str] | None:
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            sample = ", ".join(f"{m.get('name', '?')} (#{m.get('id', '?')})" for m in matches[:6])
            return None, f"Ambiguous channel `{q}` matches: {sample}."
        return None

    for matcher in (
        lambda ch: str(ch.get("name") or "").lower() == q_low,
        lambda ch: str(ch.get("name") or "").lower().startswith(q_low),
        lambda ch: q_low in str(ch.get("name") or "").lower(),
    ):
        res = _pick([ch for ch in channels if matcher(ch)])
        if res is not None:
            return res

    return None, f"Channel `{q}` not found."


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
        self._speaker_names: dict[int, str] = {}

        self.rights = RightsEvaluator(self.settings.rights)
        self.router = CommandRouter(self.rights)
        self.disposer = BrainDisposer(self.router)
        self.skills = SkillRegistry(paths.effective_skills_dir)

        self.ipc = ipc or MediaIpcClient(paths.media_socket)
        self.ipc.set_handlers(on_event=self._on_ipc_event, on_rx_voice=self._on_rx_voice)
        self.ocr_worker = None

        self.library = LocalLibrary(paths.music_dir)
        self.tidal = TidalSessionManager(
            paths.data_dir / ".tidal-session.json",
            get_music_settings=lambda: self.settings.music,
        )
        self.music = MusicController(
            self.db,
            self.ipc,
            self.library,
            get_settings=lambda: self.settings,
            tidal_manager=self.tidal,
            get_secrets=lambda: self.secrets,
        )
        self.llm = LlmClient(self.settings.llm, secrets)
        self.doctrine = DoctrineStore(paths.doctrine_dir, self.db, self.rights, self.settings.rag, self.llm)
        self.economy = EconomyService(self.db, self.settings.economy, secrets)
        self.roast = RoastService(self.db, self.settings.roast, self.llm)
        self.valheim = ValheimModService(self.settings.valheim, self.llm)
        self.ops_scribe = OpsScribe()
        self.hud = TsHudSynchronizer(self.ipc, self.db)
        self.voice: VoiceEngine = self._build_voice_engine()
        self.radio = RadioDirector(
            self.db,
            self.library,
            self.music,
            self.settings.radio,
            speak_callback=self._speak_via_active_voice,
            llm=self.llm,
            external_resolver=lambda q: self.music.resolve_query(
                q,
                requested_by="RadioDirector",
                tidal_token=self.secrets.tidal_token,
                tidal_refresh_token=self.secrets.tidal_refresh_token,
                spotify_client_id=self.secrets.spotify_client_id,
                spotify_client_secret=self.secrets.spotify_client_secret,
            ),
        )
        self.file_drop = FileDropWatcher(
            paths.ts_files_dir,
            self.db,
            self.doctrine,
            paths.music_dir,
            ship_list_filename=self.settings.economy.ship_list_filename,
            on_ship_list=lambda text: sync_ship_list_to_db(self.db, text),
            on_screenshot=self._on_screenshot_drop,
        )

        self.music.on_change(self._on_player_changed)
        self.music.on_idle(self._fill_radio_when_ready)
        self._announced_track_key = ""
        self._last_synced_nickname = ""
        self._radio_paused_alone = False
        self._alone_last_track: Track | None = None
        self._user_stopped_radio = False
        self._alone_stop_task: asyncio.Task[None] | None = None
        self._library_ready = False
        self._radio_pending = False
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._register_all_commands()
        self.skills.update_reserved_commands(set(self.router.registered_commands))
        self.skills.reload()
        self.router.set_skill_dispatcher(self._dispatch_skill_command)
        self._build_ocr_worker()

    # ── OCR Ingest (owned by moneypenny.ocr_ingest) ───────────────────────

    def _ocr_dictionaries_provider(self) -> CanonicalDictionaries:
        commodities: list[str] = []
        seen_comm: set[str] = set()
        for name in [*(o.name for o in ORE_CATALOG), *DEFAULT_SC_COMMODITIES]:
            key = name.strip().lower()
            if key and key not in seen_comm:
                commodities.append(name)
                seen_comm.add(key)

        terminals: list[str] = []
        seen_term: set[str] = set()
        for name in DEFAULT_SC_TERMINALS:
            key = name.strip().lower()
            if key and key not in seen_term:
                terminals.append(name)
                seen_term.add(key)

        ships: list[str] = []
        seen_ships: set[str] = set()
        try:
            snaps = self.db.list_terminal_snapshots(limit=50)
            for snap in snaps:
                name = str(snap.get("terminal_name") or "").strip()
                if name and name.lower() not in seen_term:
                    terminals.append(name)
                    seen_term.add(name.lower())
                for price in snap.get("prices") or []:
                    comm = str(price.get("commodity") or "").strip()
                    if comm and comm.lower() not in seen_comm:
                        commodities.append(comm)
                        seen_comm.add(comm.lower())
        except Exception:  # noqa: BLE001
            log.debug("OCR dictionaries: snapshots unavailable")
        try:
            fleet = self.db.list_fleet()
            for row in fleet:
                ship = str(row.get("ship_name") or "").strip()
                if ship and ship.lower() not in seen_ships:
                    ships.append(ship)
                    seen_ships.add(ship.lower())
        except Exception:  # noqa: BLE001
            log.debug("OCR dictionaries: fleet unavailable")
        uex_medians: dict[str, float] = {}
        try:
            uex_medians = self.db.cached_uex_median_prices()
        except Exception:  # noqa: BLE001
            log.debug("OCR dictionaries: UEX median cache unavailable")
        return CanonicalDictionaries(
            commodities=commodities,
            terminals=terminals,
            ships=ships,
            uex_median_prices=uex_medians,
        )

    async def _on_ocr_event(self, event_name: str, payload: dict) -> None:
        try:
            self.events.publish(f"ocr_ingest:{event_name}", payload)
        except Exception:  # noqa: BLE001
            log.debug("OCR ingest event publish failed")

    def _make_vision_ocr_config(self) -> VisionOcrConfig:
        llm = self.settings.llm
        vision_url = (llm.vision_url or "").strip() or llm.primary_url
        vision_model = (llm.vision_model or "").strip() or llm.primary_model
        uploads_dir = self.paths.data_dir / "ingest_uploads"
        return VisionOcrConfig(
            enabled=llm.enabled,
            llm_base_url=vision_url,
            vision_model=vision_model,
            llm_api_key=self.secrets.llm_api_key or None,
            uploads_dir=uploads_dir,
        )

    def _build_ocr_worker(self) -> None:
        try:
            runner = VisionOcrRunner(self._make_vision_ocr_config())
            self.ocr_worker = OcrIngestWorker(
                db_path=self.paths.db_path,
                runner=runner,
                dictionaries_provider=self._ocr_dictionaries_provider,
                on_event=self._on_ocr_event,
            )
        except Exception as exc:  # noqa: BLE001 - keep the app booting if worker init fails
            self.ocr_worker = None
            log.warning("OCR ingest worker disabled: %s", exc)

    @property
    def ocr_ingest_available(self) -> bool:
        return self.ocr_worker is not None

    async def _speak_via_active_voice(self, text: str) -> bool:
        return await self.voice.speak(text)

    def _build_voice_engine(self) -> VoiceEngine:
        if self.settings.voice.mode == "duplex":
            return DuplexVoiceEngine(
                self.settings.voice,
                self.ipc,
                on_tool_call=self._on_duplex_tool_call,
                on_transcript=self._on_voice_transcript_tap,
                on_sidecar=self._on_duplex_sidecar,
                stt_api_key=self.secrets.stt_api_key,
            )
        return CascadedVoiceEngine(
            self.settings.voice,
            self.ipc,
            self._on_voice_utterance,
            on_transcript=self._on_voice_transcript_tap,
            stt_api_key=self.secrets.stt_api_key,
        )

    def reload_settings(self, new_settings: AppSettings) -> int:
        old_icecast = self.settings.radio.icecast_url
        prev_voice = self.settings.voice
        version = self.db.save_settings(new_settings)
        self.settings = new_settings
        self.rights.settings = new_settings.rights
        self.llm.settings = new_settings.llm
        self.doctrine.settings = new_settings.rag
        self.economy.settings = new_settings.economy
        self.roast.settings = new_settings.roast
        self.valheim.settings = new_settings.valheim
        self.radio.settings = new_settings.radio
        self.radio.enabled = new_settings.radio.enabled
        if self.ocr_worker is not None:
            self.ocr_worker.update_runner_config(self._make_vision_ocr_config())

        voice_rebuild_keys = (
            "mode",
            "whisper_url",
            "whisper_model",
            "piper_model_path",
            "silero_vad_path",
            "duplex_ws_url",
            "duplex_parallel_stt",
            "kws_model_dir",
            "duplex_require_wake",
            "duplex_sidecar_llm",
            "vad_threshold",
            "duplex_rx_rate",
            "duplex_voice_prompt",
        )
        if any(getattr(new_settings.voice, k) != getattr(prev_voice, k) for k in voice_rebuild_keys):
            old_voice = self.voice
            self.voice = self._build_voice_engine()
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(old_voice.close())
                if isinstance(self.voice, DuplexVoiceEngine):
                    self.voice.start()
        else:
            self.voice.settings = new_settings.voice  # type: ignore[attr-defined]

        if old_icecast != new_settings.radio.icecast_url and self.ipc.connected:
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(self.ipc.set_icecast(new_settings.radio.icecast_url))
        if self.ipc.connected:
            rx_rate = new_settings.voice.duplex_rx_rate if new_settings.voice.mode == "duplex" else 16000
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(self.ipc.set_rx_voice_config(rx_rate))
        if (
            new_settings.bot_nickname.strip() != self._last_synced_nickname
            and self.ipc.connected
            and self.ipc.ts_connected
        ):
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(self._sync_bot_nickname())
        if new_settings.radio.empty_channel_stop_sec < 0 and self._alone_stop_task is not None:
            self._cancel_alone_stop_task()
            self._radio_paused_alone = False
        elif self.ipc.connected and self.ipc.ts_connected:
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(self._reconcile_ts_presence())
        self._schedule_hud_sync()
        self.events.publish("activity", {"kind": "settings", "msg": f"Settings updated (v{version})"})
        return version

    async def start(self) -> None:
        # Attach to media before the library scan so a restart keeps the song
        # that is already decoding and can claim it before the scan finishes.
        self.ipc.start()
        if isinstance(self.voice, DuplexVoiceEngine):
            self.voice.start()
        await asyncio.to_thread(self.library.scan)
        await asyncio.to_thread(self.library.sync_tags_to_db, self.db)
        self._library_ready = True
        if self._radio_should_fill():
            await self._fill_radio_when_ready()
        self._bg_tasks.append(asyncio.create_task(self._presence_reconcile_loop(), name="presence-reconcile"))
        if self.settings.rag.auto_watch_file_drop and self.paths.ts_files_dir:
            self._bg_tasks.append(asyncio.create_task(self._file_drop_loop(), name="file-drop"))
        if self.settings.economy.enabled and self.settings.economy.patch_diff_interval_hours > 0:
            self._bg_tasks.append(asyncio.create_task(self._patch_diff_loop(), name="patch-diff"))
        if self.ocr_worker is not None:
            try:
                (self.paths.data_dir / "ingest_uploads").mkdir(parents=True, exist_ok=True, mode=0o700)
                await self.ocr_worker.start()
            except Exception as exc:  # noqa: BLE001
                log.warning("OCR ingest worker failed to start: %s", exc)
                self.ocr_worker = None

    async def stop(self) -> None:
        if self._alone_stop_task is not None:
            self._alone_stop_task.cancel()
            self._alone_stop_task = None
        for task in self._bg_tasks:
            task.cancel()
        self._bg_tasks.clear()
        if self.ocr_worker is not None:
            try:
                await self.ocr_worker.stop()
            except Exception as exc:  # noqa: BLE001
                log.warning("OCR ingest worker stop failed: %s", exc)
            self.ocr_worker = None
        await self.ipc.stop()
        await self.voice.close()
        await self.tidal.close()
        await self.llm.close()
        await self.economy.close()
        self.db.close()

    async def _patch_diff_loop(self) -> None:
        while True:
            interval_h = max(0.0, float(self.settings.economy.patch_diff_interval_hours))
            if interval_h <= 0.0:
                await asyncio.sleep(300.0)
                continue
            await asyncio.sleep(interval_h * 3600.0)
            if not self.settings.economy.enabled:
                continue
            try:
                res = await self.economy.run_patch_diff(llm=self.llm)
                if res.get("kg_facts_added"):
                    self.events.publish(
                        "activity",
                        {"kind": "patchdiff", "msg": f"Patch diff recorded {res['kg_facts_added']} change(s)."},
                    )
            except Exception as exc:
                log.warning("patch-diff loop failed: %s", exc)

    async def _file_drop_loop(self) -> None:
        while True:
            try:
                items = await self.file_drop.poll_once()
                for item in items:
                    if item["kind"] == "audio":
                        await asyncio.to_thread(self.library.scan)
                    self.events.publish(
                        "activity",
                        {"kind": "file_drop", "msg": f"Ingested {item['kind']}: {item['name']}"},
                    )
            except Exception as exc:
                log.warning("file-drop poll failed: %s", exc)
            if self.paths.ts_files_dir:
                await wait_for_fs_change(self.paths.ts_files_dir, timeout=15.0)
            else:
                await asyncio.sleep(15.0)

    async def _on_screenshot_drop(self, img_bytes: bytes, mime_type: str, filename: str) -> dict[str, Any] | None:
        if self.ocr_worker is not None:
            if not (0 < len(img_bytes) <= MAX_SCREENSHOT_BYTES):
                return None
            try:
                res = await self.ocr_worker.enqueue_file(
                    owner_key="ts_drop",
                    source_channel=f"ts_drop:{filename}",
                    file_bytes=img_bytes,
                    filename=filename,
                    uploads_dir=self.paths.data_dir / "ingest_uploads",
                )
            except ValueError:
                log.debug("TS file-drop screenshot rejected by ingest worker: %s", filename)
                return None
            return {"ingest_job_id": res.ingest_job_id, "terminal_name": f"ingest_job:{res.ingest_job_id}"}
        return await self.economy.ingest_terminal_screenshot(
            img_bytes,
            mime_type,
            llm=self.llm,
            source=f"ts_drop:{filename}",
            created_by="ts_drop",
        )

    def _radio_should_fill(self) -> bool:
        music = self.music
        if not (self._radio_pending or self.radio.enabled):
            return False
        if music.current is not None or music.paused or music.queue:
            return False
        return bool(getattr(music, "_resumed_saved_queue", False))

    async def _fill_radio_when_ready(self, *, bypass_gate: bool = False) -> None:
        if not self._library_ready:
            self._radio_pending = True
            return
        self._radio_pending = False
        if (
            not bypass_gate
            and self.settings.radio.empty_channel_stop_sec >= 0
            and self.ipc.connected
            and self.ipc.ts_connected
        ):
            _, _, _, _, own_humans, non_afk = await self._gather_ts_presence()
            if not own_humans and not non_afk:
                self._radio_paused_alone = True
                return
        await self.radio.on_player_idle()

    def _track_from_playback(self, playback: dict[str, Any]) -> Track | None:
        track_id = str(playback.get("track_id") or "").strip()
        if not track_id:
            return None
        source = str(playback.get("source") or "")
        for row in self.db.recent_plays(8):
            if str(row.get("song_id") or "") != track_id:
                continue
            return Track(
                track_key=track_id,
                platform=str(row.get("platform") or "stream"),
                source=source or track_id,
                title=str(row.get("song_name") or track_id),
                artist=str(row.get("artist") or ""),
                album=str(row.get("album") or ""),
            )
        if self._library_ready and track_id.startswith("local:"):
            local = self.library.get_by_key(track_id)
            if local is not None:
                return local
        return Track(
            track_key=track_id,
            platform="stream",
            source=source or track_id,
            title=track_id,
        )

    async def _adopt_live_playback(self) -> None:
        """Claim the song media is already playing so a track end still advances radio."""
        if self.music.current is not None:
            return
        status = await self.ipc.get_status()
        playback = (status or {}).get("playback")
        if not isinstance(playback, dict) or not playback.get("playing"):
            return
        track = self._track_from_playback(playback)
        if track is None:
            return
        self.music.current = track
        self.music.paused = bool(playback.get("paused"))
        volume = playback.get("volume")
        if isinstance(volume, (int, float)):
            self.music.volume = max(0.0, min(100.0, float(volume)))

    async def _announce_now_playing(self, snap: dict[str, Any] | None = None) -> None:
        if not self.settings.hud.announce_now_playing:
            return
        if snap is None:
            snap = self.music.snapshot()
        cur = snap.get("current")
        if not isinstance(cur, dict):
            return
        key = str(cur.get("track_key") or "")
        if not key or key == self._announced_track_key:
            return
        if snap.get("paused"):
            self._announced_track_key = key
            return
        if not self.ipc.connected or not self.ipc.ts_connected:
            return
        line = format_now_playing_line(
            str(cur.get("title") or ""),
            str(cur.get("artist") or ""),
            str(cur.get("album") or ""),
        )
        if await self.ipc.send_chat(line, target="channel"):
            self._announced_track_key = key
            log.info("channel now playing: %s", line)

    async def _on_player_changed(self) -> None:
        snap = self.music.snapshot()
        self.events.publish("player", snap)
        if self.ipc.connected and self.ipc.ts_connected:
            await self.ipc.send_cmd({"cmd": "set_away", "playing": bool(snap["playing"] and not snap["paused"])})
        await self.hud.sync_now(
            settings=self.settings,
            player_snap=snap,
            radio_status=self.radio.status(),
            op_status=self.ops_scribe.status_summary(),
        )
        await self._announce_now_playing(snap)

    def _schedule_hud_sync(self) -> None:
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            loop.create_task(
                self.hud.sync_now(
                    settings=self.settings,
                    player_snap=self.music.snapshot(),
                    radio_status=self.radio.status(),
                    op_status=self.ops_scribe.status_summary(),
                )
            )

    def _cancel_alone_stop_task(self) -> None:
        if self._alone_stop_task is not None:
            self._alone_stop_task.cancel()
            self._alone_stop_task = None

    def _clear_alone_and_manual_stop(self) -> None:
        self._cancel_alone_stop_task()
        self._radio_paused_alone = False
        self._user_stopped_radio = False
        self._alone_last_track = None

    async def _gather_ts_presence(
        self,
        *,
        clients: list[dict[str, Any]] | None = None,
        channels: list[dict[str, Any]] | None = None,
        own_cid_override: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[int], int, list[dict[str, Any]], list[dict[str, Any]]]:
        if (
            (self.ipc.ts_client_id <= 0 or self.ipc.ts_channel_id <= 0)
            and own_cid_override is None
            and hasattr(self.ipc, "get_status")
        ):
            st = await self.ipc.get_status()
            if isinstance(st, dict):
                if int(st.get("ts_client_id") or 0) > 0:
                    self.ipc.ts_client_id = int(st["ts_client_id"])
                if int(st.get("ts_channel_id") or 0) > 0:
                    self.ipc.ts_channel_id = int(st["ts_channel_id"])
        if clients is None:
            clients = await self.ipc.list_clients()
        if channels is None:
            channels = await self.ipc.list_channels()
        for c in clients:
            if c.get("id") and c.get("nickname"):
                self._speaker_names[int(c["id"])] = str(c["nickname"])
        afk_cids = {int(ch.get("id", 0)) for ch in channels if is_afk_channel_name(str(ch.get("name") or ""))}
        if own_cid_override is not None and own_cid_override > 0:
            own_cid = own_cid_override
        else:
            own_cid = self.ipc.ts_channel_id
            if self.ipc.ts_client_id > 0:
                for c in clients:
                    if int(c.get("id", 0)) == self.ipc.ts_client_id and int(c.get("channel_id", 0)) > 0:
                        own_cid = int(c["channel_id"])
                        self.ipc.ts_channel_id = own_cid
                        break
        active_own_humans = (
            [
                c
                for c in clients
                if int(c.get("client_type", 0)) == 0
                and int(c.get("id", 0)) != self.ipc.ts_client_id
                and int(c.get("channel_id", 0)) == own_cid
            ]
            if own_cid > 0 and own_cid not in afk_cids
            else []
        )
        non_afk_humans = [
            c
            for c in clients
            if int(c.get("client_type", 0)) == 0
            and int(c.get("id", 0)) != self.ipc.ts_client_id
            and int(c.get("channel_id", 0)) > 0
            and int(c.get("channel_id", 0)) not in afk_cids
        ]
        return clients, channels, afk_cids, own_cid, active_own_humans, non_afk_humans

    async def _maybe_autofollow(
        self,
        *,
        clients: list[dict[str, Any]] | None = None,
        channels: list[dict[str, Any]] | None = None,
    ) -> int | None:
        if not (self.settings.auto_follow or self.settings.idle_channel.strip()):
            return None
        if not self.ipc.connected or not self.ipc.ts_connected:
            return None
        if clients is None:
            clients = await self.ipc.list_clients()
        for c in clients:
            if c.get("id") and c.get("nickname"):
                self._speaker_names[int(c["id"])] = str(c["nickname"])
        if channels is None:
            channels = await self.ipc.list_channels()
        target_cid, target_name = pick_autofollow_target(
            clients,
            channels,
            self_client_id=self.ipc.ts_client_id,
            current_channel_id=self.ipc.ts_channel_id,
            auto_follow=self.settings.auto_follow,
            idle_channel=self.settings.idle_channel,
        )
        if target_cid is not None:
            if hasattr(self.ipc, "join_channel_rpc"):
                moved, _ = await self.ipc.join_channel_rpc(channel_id=target_cid)
            elif hasattr(self.ipc, "join_channel"):
                moved = await self.ipc.join_channel(channel_id=target_cid)
            else:
                moved = False
            if moved:
                self.ipc.ts_channel_id = target_cid
                return target_cid
        elif target_name is not None:
            if hasattr(self.ipc, "join_channel_rpc"):
                moved, _ = await self.ipc.join_channel_rpc(channel_name=target_name)
            elif hasattr(self.ipc, "join_channel"):
                moved = await self.ipc.join_channel(channel_name=target_name)
            else:
                moved = False
            if moved:
                match = next(
                    (
                        ch
                        for ch in channels
                        if str(ch.get("name") or "").strip().lower() == target_name.strip().lower()
                    ),
                    None,
                )
                if match and int(match.get("id", 0)) > 0:
                    cid = int(match["id"])
                    self.ipc.ts_channel_id = cid
                    return cid
        return None

    async def _sync_bot_nickname(self) -> None:
        nick = self.settings.bot_nickname.strip()[:30]
        if not nick or not self.ipc.connected or not self.ipc.ts_connected:
            return
        if nick == self._last_synced_nickname:
            return
        if await self.ipc.set_nickname(nick):
            self._last_synced_nickname = nick

    async def _maybe_radio_presence_gate(
        self,
        *,
        clients: list[dict[str, Any]] | None = None,
        channels: list[dict[str, Any]] | None = None,
        own_cid_override: int | None = None,
    ) -> None:
        grace = int(self.settings.radio.empty_channel_stop_sec)
        if grace < 0 or not self.ipc.connected or not self.ipc.ts_connected:
            return
        _clients, _channels, _afk_cids, own_cid, active_own_humans, _non_afk = await self._gather_ts_presence(
            clients=clients, channels=channels, own_cid_override=own_cid_override
        )
        if own_cid <= 0:
            return
        if active_own_humans:
            self._cancel_alone_stop_task()
            should_resume = self._radio_paused_alone or (
                self.radio.enabled
                and self.music.current is None
                and not self.music.paused
                and not self._user_stopped_radio
            )
            if should_resume:
                was_alone = self._radio_paused_alone
                self._radio_paused_alone = False
                if self.music.current is not None and self.music.paused:
                    self._alone_last_track = None
                    await self.music.resume()
                    self.events.publish(
                        "activity",
                        {"kind": "radio", "msg": "Resumed playback — listener joined channel."},
                    )
                elif self.music.current is None:
                    if self.music.queue:
                        self._alone_last_track = None
                        await self.music.play_next()
                    elif self.radio.enabled and not self._user_stopped_radio:
                        self._alone_last_track = None
                        await self._fill_radio_when_ready(bypass_gate=True)
                    elif was_alone and self._alone_last_track is not None:
                        last = self._alone_last_track
                        self._alone_last_track = None
                        await self.music.enqueue(last, play_now=True)
            return

        if self.music.current is None:
            # A paused restore has no current track. A user pause must stay paused
            # when someone joins; only an empty-channel pause is allowed to resume.
            if self.music.paused and self.music.paused_reason != "alone":
                return
            # Hold a saved queue even when RadioDirector is off. radio.enabled
            # only decides whether to fill dead air, not whether to start a
            # restored queue into an empty channel.
            if self.music.queue or (self.radio.enabled and not self._user_stopped_radio):
                self._radio_paused_alone = True
            return
        if self.music.paused or self._radio_paused_alone:
            return
        if self._alone_stop_task is not None and not self._alone_stop_task.done():
            return

        async def _pause_for_empty() -> None:
            self._alone_last_track = self.music.current
            self._radio_paused_alone = True
            await self.music.pause(reason="alone")
            self.events.publish(
                "activity",
                {"kind": "radio", "msg": "Paused playback while TeamSpeak channel is empty."},
            )

        async def _pause_later() -> None:
            try:
                if grace > 0:
                    await asyncio.sleep(grace)
                c_now, ch_now, _afk, _own, own_humans_now, non_afk_now = await self._gather_ts_presence()
                moved_cid: int | None = None
                if not own_humans_now and self.settings.auto_follow and non_afk_now:
                    moved_cid = await self._maybe_autofollow(clients=c_now, channels=ch_now)
                    if moved_cid is not None:
                        _, _, _, _, own_humans_now, _ = await self._gather_ts_presence(
                            clients=c_now, channels=ch_now, own_cid_override=moved_cid
                        )
                if not own_humans_now and self.music.current is not None and not self.music.paused:
                    await _pause_for_empty()
            except asyncio.CancelledError:
                return
            finally:
                self._alone_stop_task = None

        if grace == 0:
            await _pause_for_empty()
        else:
            self._alone_stop_task = asyncio.create_task(_pause_later(), name="radio-alone-stop")

    async def _reconcile_ts_presence(self) -> None:
        if not self.ipc.connected or not self.ipc.ts_connected:
            return
        clients = await self.ipc.list_clients()
        channels = await self.ipc.list_channels()
        moved_cid = await self._maybe_autofollow(clients=clients, channels=channels)
        await self._maybe_radio_presence_gate(
            clients=clients, channels=channels, own_cid_override=moved_cid
        )
        if isinstance(self.voice, DuplexVoiceEngine):
            _clients, _channels, _afk, _own, humans, _non = await self._gather_ts_presence(
                clients=clients, channels=channels, own_cid_override=moved_cid
            )
            self.voice.set_channel_human_count(len(humans))

    async def _presence_reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(30.0)
            try:
                await self._reconcile_ts_presence()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("presence reconcile loop error: %s", exc)

    # ── IPC & Voice Event Handling ───────────────────────────────────────────

    async def _on_ipc_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("event")
        if etype == "hello":
            if self.settings.radio.icecast_url.strip():
                await self.ipc.set_icecast(self.settings.radio.icecast_url.strip())
            rx_rate = (
                self.settings.voice.duplex_rx_rate
                if self.settings.voice.mode == "duplex"
                else 16000
            )
            await self.ipc.set_rx_voice_config(rx_rate)
            log.info("media IPC connected (ts_connected=%s, our_clid=%s)", self.ipc.ts_connected, self.ipc.ts_client_id)
            await self._adopt_live_playback()
            self.music.arm_saved_queue()
            if self.music.paused and self.music.paused_reason == "alone":
                self._radio_paused_alone = True
            elif not self.music.paused:
                self.music.paused_reason = None
            if self.ipc.ts_connected:
                await self._sync_bot_nickname()
                await self._reconcile_ts_presence()
            try:
                if self._radio_paused_alone and not self.music.paused:
                    # Channel is empty. Leave the saved queue sitting; a listener
                    # joining starts it. Mark the decision done so radio does not
                    # fill over that queue.
                    self.music._resumed_saved_queue = True
                else:
                    await self.music.play_armed_queue()
            except Exception:
                log.exception("could not resume the saved music queue")
            if self.ipc.ts_connected:
                self._schedule_hud_sync()
                await self._announce_now_playing()
            if self._library_ready and self.music.current is None and not self.music.paused and not self.music.queue:
                await self._fill_radio_when_ready()
            return
        elif etype == "player_track_ended":
            if self._radio_paused_alone:
                self._alone_last_track = self._alone_last_track or self.music.current
                self.music.note_playback_cleared()
                await self._on_player_changed()
                return
            else:
                await self.music.handle_track_ended(str(ev.get("track_id") or ""))
        elif etype == "player_track_error":
            self.events.publish(
                "activity",
                {"kind": "error", "msg": f"Playback error: {ev.get('error')}"},
            )
            if self._radio_paused_alone:
                self._alone_last_track = self._alone_last_track or self.music.current
                self.music.note_playback_cleared()
                await self._on_player_changed()
            else:
                await self.music.handle_track_ended(str(ev.get("track_id") or ""))
        elif etype in ("ts_chat", "ts_poke"):
            invoker_id = int(ev.get("invoker_id", 0))
            invoker_uid = str(ev.get("invoker_uid") or "")
            invoker_name = str(ev.get("invoker_name") or "Unknown")
            if invoker_id > 0:
                self._speaker_names[invoker_id] = invoker_name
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
            if body.startswith("!"):
                log.info("ts command %s from %s", body.split(None, 1)[0][:40], invoker_name)
            res = await self.router.dispatch_text(body, ident)
            if res is not None:
                target = "client" if etype == "ts_poke" else "channel"
                sent = await self.ipc.send_chat(res.reply, target=target, target_id=invoker_id)
                if not sent:
                    log.warning("ts reply was not written to media (%s)", body.split(None, 1)[0][:40])
                self.events.publish("activity", {"kind": "reply", "msg": f"-> {res.reply[:160]}"})
            elif etype == "ts_chat":
                self.roast.maybe_capture(invoker_uid, invoker_name, body)
        elif etype == "ts_connected":
            self.events.publish("activity", {"kind": etype, "msg": "TeamSpeak session connected"})
            await self._sync_bot_nickname()
            await self._reconcile_ts_presence()
            self._schedule_hud_sync()
            await self._announce_now_playing()
        elif etype == "ts_client_enter":
            cid = int(ev.get("client_id", 0))
            nick = str(ev.get("nickname") or "")
            if cid > 0 and nick:
                self._speaker_names[cid] = nick
            self.events.publish("activity", {"kind": etype, "msg": f"Client entered: {nick} (#{cid})"})
            await self._reconcile_ts_presence()
        elif etype in ("ts_client_leave", "ts_client_moved"):
            if etype == "ts_client_leave":
                cid = int(ev.get("client_id", 0))
                self._speaker_names.pop(cid, None)
                if hasattr(self.voice, "remove_speaker"):
                    self.voice.remove_speaker(cid)
            self.events.publish("activity", {"kind": etype, "msg": str(ev)})
            await self._reconcile_ts_presence()
        elif etype == "ts_disconnected":
            self._last_synced_nickname = ""
            self._cancel_alone_stop_task()
            if (
                self.settings.radio.empty_channel_stop_sec >= 0
                and self.music.current is not None
                and not self.music.paused
            ):
                self._alone_last_track = self.music.current
                self._radio_paused_alone = True
                await self.music.pause(reason="alone")
            self.events.publish("activity", {"kind": etype, "msg": str(ev.get("reason") or "disconnected")})
        elif etype == "error":
            log.warning("media error: %s", ev.get("message"))

    async def _on_rx_voice(
        self,
        speaker_id: int,
        dtx: bool,
        pcm_16k: bytes,
        *,
        sample_rate: int = 16000,
        is_whisper: bool = False,
    ) -> None:
        await self.voice.push_rx_pcm(
            speaker_id, dtx, pcm_16k, sample_rate=sample_rate, is_whisper=is_whisper
        )

    async def _resolve_speaker_identity(self, speaker_id: int) -> Identity:
        clients = await self.ipc.list_clients()
        matched = next((c for c in clients if int(c.get("id", -1)) == speaker_id), None)
        if matched and matched.get("nickname"):
            self._speaker_names[speaker_id] = str(matched["nickname"])
        fallback_name = self._speaker_names.get(speaker_id, f"Speaker#{speaker_id}")
        return Identity(
            source="ts_voice",
            uid=str(matched.get("uid") or f"clid:{speaker_id}") if matched else f"clid:{speaker_id}",
            name=str(matched.get("nickname") or fallback_name) if matched else fallback_name,
            client_id=speaker_id,
            server_groups=tuple(matched.get("server_groups") or ()) if matched else (),
        )

    async def _on_voice_transcript_tap(self, speaker_id: int, transcript: str) -> None:
        """Passive zero-extra-GPU transcript tap feeding `OpsScribe` during active operations (`E1`)."""
        if not self.ops_scribe.is_recording:
            return
        callsign = self._speaker_names.get(speaker_id)
        if not callsign and self.ipc.connected:
            ident = await self._resolve_speaker_identity(speaker_id)
            callsign = ident.name
        self.ops_scribe.record_voice(callsign or f"Speaker#{speaker_id}", transcript)
        self._schedule_hud_sync()

    async def _on_duplex_tool_call(self, speaker_id: int, tool_name: str, raw_args: str) -> str:
        ident = await self._resolve_speaker_identity(speaker_id)
        res = await self.disposer.dispose_tool_call(tool_name, raw_args, ident)
        self.events.publish(
            "activity",
            {"kind": "duplex_tool", "msg": f"{ident.name} (duplex): {tool_name} {raw_args} -> {res.reply[:120]}"},
        )
        return res.reply

    async def _on_voice_utterance(self, speaker_id: int, payload: str) -> str | None:
        accepted, det_cmd = voice_command_shape_ok(payload, self.settings.voice.user_aliases)
        if not accepted:
            return None
        if det_cmd is None:
            det_cmd = self.skills.match_voice_utterance(payload)

        ident = await self._resolve_speaker_identity(speaker_id)
        if det_cmd is None and self.settings.voice.stream_tts:
            allowed, reason = self.rights.check_command("ask", ident)
            if not allowed:
                await self.ipc.send_chat(reason, target="channel")
                return reason
            reply = await self.voice.speak_stream(self._stream_ai_turn(payload, ident, analyst=False))
            if reply:
                self.events.publish(
                    "activity", {"kind": "voice", "msg": f"{ident.name} (voice): {payload} -> {reply[:120]}"}
                )
                await self.ipc.send_chat(reply, target="channel")
            # Already spoken incrementally via speak_stream (`O1`)
            return None

        cmd_text = det_cmd if det_cmd else f"!ask {payload}"
        res = await self.router.dispatch_text(cmd_text, ident)
        if res is None:
            return None
        self.events.publish(
            "activity", {"kind": "voice", "msg": f"{ident.name} (voice): {payload} -> {res.reply[:120]}"}
        )
        await self.ipc.send_chat(res.reply, target="channel")
        return res.reply

    @staticmethod
    def _clean_for_speech(text: str) -> str:
        return clean_for_speech(text)

    async def _on_duplex_sidecar(
        self, speaker_id: int, payload: str, det_cmd: str | None
    ) -> SidecarReply | None:
        """Option 1 sidecar: deterministic commands only unless duplex_sidecar_llm is enabled."""
        llm_allowed = self.settings.llm.enabled and self.settings.voice.duplex_sidecar_llm
        bare_doctrine = payload.strip().rstrip(".?!").lower() in {"doctrine", "list doctrine", "doctrine list"}
        if det_cmd is None and bare_doctrine:
            det_cmd = "!doctrine"
        if det_cmd is None and llm_allowed:
            det_cmd = self.skills.match_voice_utterance(payload)
        ident = await self._resolve_speaker_identity(speaker_id)
        if det_cmd is None:
            if not llm_allowed:
                return None
            allowed, reason = self.rights.check_command("ask", ident)
            if not allowed:
                return SidecarReply(chat_text=reason, spoken_text=clean_for_speech(reason) or None)
            context = await self._gather_ai_context(payload, ident)
            reply = await self.llm.chat(
                payload,
                session_key=f"{ident.uid or ident.name}:chat",
                context_blocks=context,
                analyst=False,
                disposer=self.disposer,
                caller=ident,
                extra_system=_VOICE_SIDECAR_SYSTEM_PROMPT,
            )
            if not reply or reply.startswith(
                ("AI assistant is disabled in settings.", "Unable to reach LLM backend")
            ):
                return None
            self.events.publish(
                "activity", {"kind": "voice", "msg": f"{ident.name} (duplex): {payload} -> {reply[:120]}"}
            )
            await self.ipc.send_chat(reply, target="channel")
            return SidecarReply(chat_text=reply, spoken_text=clean_for_speech(reply) or None)
        res = await self.router.dispatch_text(det_cmd, ident)
        if res is None:
            return None
        self.events.publish(
            "activity", {"kind": "voice", "msg": f"{ident.name} (duplex): {payload} -> {res.reply[:120]}"}
        )
        await self.ipc.send_chat(res.reply, target="channel")
        if bare_doctrine and det_cmd == "!doctrine" and res.ok:
            spoken: str | None = "I've posted the accessible doctrine list in chat. Which topic do you need?"
        else:
            spoken = clean_for_speech(res.reply) or None
        return SidecarReply(chat_text=res.reply, spoken_text=spoken)

    # ── Deterministic Command Handlers ───────────────────────────────────────

    def _register_all_commands(self) -> None:
        self.router.register("help", self._cmd_help)
        self.router.register("status", self._cmd_status)
        self.router.register("play", self._cmd_play)
        self.router.register("playnext", self._cmd_playnext)
        self.router.register("add", self._cmd_add)
        self.router.register("skip", self._cmd_skip)
        self.router.register("jump", self._cmd_jump)
        self.router.register("prev", self._cmd_prev)
        self.router.register("clear", self._cmd_clear)
        self.router.register("remove", self._cmd_remove)
        self.router.register("mode", self._cmd_mode)
        self.router.register("album", self._cmd_album)
        self.router.register("artist", self._cmd_artist)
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
        self.router.register("unrate", self._cmd_unrate)
        self.router.register("vote", self._cmd_vote)
        self.router.register("karaoke", self._cmd_karaoke)
        self.router.register("test", self._cmd_test)
        self.router.register("tags", self._cmd_tags)
        self.router.register("saveyt", self._cmd_saveyt)
        self.router.register("blacklist", self._cmd_blacklist)
        self.router.register("unban", self._cmd_unban)
        self.router.register("tidal", self._cmd_tidal)
        self.router.register("lyrics", self._cmd_lyrics)
        self.router.register("radio", self._cmd_radio)
        self.router.register("ask", self._cmd_ask)
        self.router.register("analyst", self._cmd_analyst)
        self.router.register("skills", self._cmd_skills)
        self.router.register("newchat", self._cmd_newchat)
        self.router.register("doctrine", self._cmd_doctrine)
        self.router.register("doctrine_search", self._cmd_doctrine_search)
        self.router.register("export", self._cmd_export)
        self.router.register("remember", self._cmd_remember)
        self.router.register("recall", self._cmd_recall)
        self.router.register("forget", self._cmd_forget)
        self.router.register("kg", self._cmd_kg)
        self.router.register("diary", self._cmd_diary)
        self.router.register("op", self._cmd_op)
        self.router.register("clients", self._cmd_clients)
        self.router.register("channels", self._cmd_channels)
        self.router.register("follow", self._cmd_follow)
        self.router.register("move", self._cmd_move)
        self.router.register("moveclient", self._cmd_moveclient)
        self.router.register("moveall", self._cmd_moveall)
        self.router.register("kick", self._cmd_kick)
        self.router.register("channelkick", self._cmd_channelkick)
        self.router.register("ban", self._cmd_ban)
        self.router.register("banlist", self._cmd_banlist)
        self.router.register("servergroup", self._cmd_servergroup)
        self.router.register("broadcast", self._cmd_broadcast)
        self.router.register("poke", self._cmd_poke)
        self.router.register("whisper", self._cmd_whisper)
        self.router.register("mine", self._cmd_mine)
        self.router.register("refine", self._cmd_refine)
        self.router.register("craft", self._cmd_workorder)
        self.router.register("workorder", self._cmd_workorder)
        self.router.register("trade", self._cmd_trade)
        self.router.register("ships", self._cmd_ships)
        self.router.register("hangar", self._cmd_ships)
        self.router.register("crew", self._cmd_crew)
        self.router.register("patchdiff", self._cmd_patchdiff)
        self.router.register("roast", self._cmd_roast)
        self.router.register("roastoptout", self._cmd_roast_optout)
        self.router.register("roastin", self._cmd_roast_in)
        self.router.register("voice", self._cmd_voice)
        self.router.register("valheim-mods", self._cmd_valheim_mods)

    async def _cmd_help(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        cmds = ", ".join(f"!{c}" for c in self.router.registered_commands)
        visible_skills = self.skills.list_for_role(self.rights.effective_role(ident))
        skills_part = (
            " | Operator skills: " + ", ".join(f"!{s.name}" for s in visible_skills) if visible_skills else ""
        )
        return CommandResult(True, f"Moneypenny v2 commands: {cmds}{skills_part}")

    async def _cmd_status(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        now_p = self.music.current.title if self.music.current else "Idle"
        ts_state = "connected" if self.ipc.ts_connected else "disconnected"
        ipc_state = "linked" if self.ipc.connected else "offline"
        radio_state = "ON" if self.radio.enabled else "off"
        op_st = self.ops_scribe.status_summary()
        op_part = f" | Op: {op_st['name']} ({op_st['entries']})" if op_st["active"] else ""
        skills_part = f" | Skills: {self.skills.count}" if self.skills.count else ""
        return CommandResult(
            True,
            f"Moneypenny v2 | IPC: {ipc_state} | TS: {ts_state} | Opus: {self.ipc.native_opus} "
            f"| Now: {now_p} | Queue: {len(self.music.queue)} | Mode: {self.music.mode} | Radio: {radio_state} "
            f"| Voice: {self.settings.voice.mode} | Model: {self.settings.llm.primary_model}{skills_part}{op_part}",
        )

    async def _enqueue_resolved_tracks(
        self, tracks: list[Track], *, play_now: bool, start_if_idle: bool = False
    ) -> CommandResult:
        self._clear_alone_and_manual_stop()
        if len(tracks) == 1:
            should_play = play_now or (start_if_idle and self.music.current is None)
            ok, msg = await self.music.enqueue(tracks[0], play_now=should_play)
            return CommandResult(ok, msg)
        loaded = 0
        first_msg = ""
        last_err = ""
        for idx, track in enumerate(tracks):
            should_play = (play_now and idx == 0) or (start_if_idle and idx == 0 and self.music.current is None)
            ok, msg = await self.music.enqueue(track, play_now=should_play, persist=False)
            if ok:
                if not first_msg:
                    first_msg = msg
                loaded += 1
            else:
                last_err = msg
        if loaded == 0:
            return CommandResult(False, last_err or "No playable tracks could be queued.")
        # Persist once after the loop instead of per-track
        self.music._persist_queue()
        if (play_now or (start_if_idle and self.music.current is not None and loaded == 1)) and first_msg:
            extra = f" (+{loaded - 1} more track(s) queued)." if loaded > 1 else ""
            return CommandResult(True, f"{first_msg}{extra}")
        return CommandResult(True, f"Queued {loaded} track(s) from collection.")

    async def _resolve_single_or_collection(self, raw: str, ident: Identity) -> list[Track]:
        cleaned = unwrap_chat_url(raw) or raw.strip()
        t_ref = parse_tidal_ref(cleaned)
        if t_ref and t_ref[0] in ("album", "playlist", "mix"):
            return await resolve_tidal_collection(
                cleaned,
                requested_by=ident.name,
                tidal_token=self.secrets.tidal_token,
                tidal_refresh_token=self.secrets.tidal_refresh_token,
                tidal_quality=self.settings.music.tidal_quality,
                tidal_manager=self.tidal,
            )
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if host in {"open.spotify.com", "spotify.com", "www.spotify.com"} and parsed.path.startswith(
            ("/album/", "/playlist/")
        ):
            col = await resolve_spotify_collection(
                cleaned,
                requested_by=ident.name,
                spotify_client_id=self.secrets.spotify_client_id,
                spotify_client_secret=self.secrets.spotify_client_secret,
                library=self.library,
            )
            if col:
                return col
        track = await self.music.resolve_query(
            cleaned,
            requested_by=ident.name,
            tidal_token=self.secrets.tidal_token,
            tidal_refresh_token=self.secrets.tidal_refresh_token,
            spotify_client_id=self.secrets.spotify_client_id,
            spotify_client_secret=self.secrets.spotify_client_secret,
        )
        return [track] if track is not None else []

    async def _cmd_tidal(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        sub = cmd.args[0].lower() if cmd.args else "status"
        if sub == "status":
            st = await self.tidal.check_status_live(
                tidal_token=self.secrets.tidal_token,
                tidal_refresh_token=self.secrets.tidal_refresh_token,
                quality=self.settings.music.tidal_quality,
            )
            mode = str(st.get("mode") or "native")
            state = "connected" if st["logged_in"] else "not connected"
            country = st["country_code"] or "-"
            bridge_part = f" | External: {st['bridge_url']}" if st.get("bridge_url") else ""
            pending_part = (
                f" | Pending login: {st['pending_login_url']} (code: {st['pending_user_code']})"
                if st.get("pending_login_url")
                else ""
            )
            return CommandResult(
                True,
                f"Tidal HiFi ({mode}): {state} | quality={st['quality']} | country={country} "
                f"| session_file={st['session_file_present']}{bridge_part}{pending_part}",
                data=st,
            )
        if sub == "login":
            if self.rights.effective_role(ident) < Role.ADMIN:
                return CommandResult(False, "Denied: `!tidal login` requires role `admin`.")
            try:
                info = await self.tidal.start_device_login(quality=self.settings.music.tidal_quality)
            except Exception as exc:  # noqa: BLE001 - never leak auth error details
                log.warning("Tidal device login start failed (%s)", type(exc).__name__)
                return CommandResult(False, "Failed to start Tidal device login.")
            return CommandResult(
                True,
                f"Authorize Tidal at {info['verification_url']} with code **{info['user_code']}** "
                f"(expires in {info['expires_in']}s).",
                data=info,
            )
        if sub == "logout":
            if self.rights.effective_role(ident) < Role.ADMIN:
                return CommandResult(False, "Denied: `!tidal logout` requires role `admin`.")
            res = self.tidal.logout()
            if asyncio.iscoroutine(res):
                await res
            return CommandResult(True, "Tidal session cleared.")
        if sub == "search":
            query = " ".join(cmd.args[1:]).strip()
            if not query:
                return CommandResult(False, "Usage: `!tidal search <query>`")
            hits = await self.tidal.search_tracks(
                query,
                requested_by=ident.name,
                tidal_token=self.secrets.tidal_token,
                tidal_refresh_token=self.secrets.tidal_refresh_token,
                quality=self.settings.music.tidal_quality,
                limit=5,
            )
            if not hits:
                return CommandResult(False, f"No Tidal results found for `{query}`.")
            lines = [
                f"{idx + 1}. **{t.title}**"
                + (f" — {t.artist}" if t.artist else "")
                + (f" [{t.album}]" if t.album else "")
                + f" (`{t.track_key}`)"
                for idx, t in enumerate(hits)
            ]
            return CommandResult(True, "Tidal HiFi results:\n" + "\n".join(lines))

        play_now = sub != "add"
        query = " ".join(cmd.args[1:]).strip() if sub in ("play", "add") else cmd.raw_args.strip()
        if not query:
            return CommandResult(
                False,
                "Usage: `!tidal [status | login | logout | search <q> | play <q|url> | add <q|url>]`",
            )
        if parse_tidal_ref(query) is not None or is_tidal_url_or_ref(query):
            tracks = await self._resolve_single_or_collection(query, ident)
        else:
            tracks = await self.tidal.search_tracks(
                query,
                requested_by=ident.name,
                tidal_token=self.secrets.tidal_token,
                tidal_refresh_token=self.secrets.tidal_refresh_token,
                quality=self.settings.music.tidal_quality,
                limit=1,
            )
        if not tracks:
            return CommandResult(False, f"Could not resolve Tidal track for `{query}`.")
        return await self._enqueue_resolved_tracks(
            tracks, play_now=play_now, start_if_idle=(not play_now and len(tracks) > 1)
        )

    async def _cmd_play(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!play <track, YouTube query, or URL>`")
        tracks = await self._resolve_single_or_collection(cmd.raw_args, ident)
        if not tracks:
            return CommandResult(False, f"Could not resolve playable track for `{cmd.raw_args}`.")
        return await self._enqueue_resolved_tracks(tracks, play_now=True)

    async def _cmd_playnext(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!playnext <track, YouTube query, or URL>`")
        track = await self.music.resolve_query(
            cmd.raw_args,
            requested_by=ident.name,
            tidal_token=self.secrets.tidal_token,
            tidal_refresh_token=self.secrets.tidal_refresh_token,
            spotify_client_id=self.secrets.spotify_client_id,
            spotify_client_secret=self.secrets.spotify_client_secret,
        )
        if track is None:
            return CommandResult(False, f"Could not resolve playable track for `{cmd.raw_args}`.")
        self._clear_alone_and_manual_stop()
        ok, msg = await self.music.enqueue(track, play_next=True)
        return CommandResult(ok, msg)

    async def _cmd_add(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!add <track, YouTube query, or URL>`")
        tracks = await self._resolve_single_or_collection(cmd.raw_args, ident)
        if not tracks:
            return CommandResult(False, f"Could not resolve playable track for `{cmd.raw_args}`.")
        return await self._enqueue_resolved_tracks(tracks, play_now=False, start_if_idle=(len(tracks) > 1))

    async def _cmd_skip(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        nxt = await self.music.play_next(force_skip=True)
        if nxt:
            return CommandResult(True, f"Skipped -> Now playing: **{nxt.title}**")
        return CommandResult(True, "Skipped. Queue is now empty.")

    async def _cmd_jump(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args or not cmd.args[0].isdigit():
            return CommandResult(False, "Usage: `!jump <queue_position>`")
        pos = int(cmd.args[0])
        target = await self.music.jump_to(pos)
        if target is None:
            return CommandResult(False, f"Queue position #{pos} is out of range.")
        return CommandResult(True, f"Jumped to #{pos}: **{target.title}**")

    async def _cmd_prev(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        prev = await self.music.play_previous()
        if prev is None:
            return CommandResult(False, "No previous track in history.")
        return CommandResult(True, f"Playing previous track: **{prev.title}**")

    async def _cmd_clear(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        removed = self.music.clear_queue()
        return CommandResult(True, f"Cleared {removed} track(s) from the queue.")

    async def _cmd_remove(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args or not cmd.args[0].isdigit():
            return CommandResult(False, "Usage: `!remove <queue_position>`")
        pos = int(cmd.args[0])
        removed = self.music.remove_from_queue(pos)
        if removed is None:
            return CommandResult(False, f"Queue position #{pos} is out of range.")
        return CommandResult(True, f"Removed #{pos} from queue: **{removed.title}**")

    async def _cmd_mode(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(True, f"Playback mode: `{self.music.mode}` (seq | loop | random | rloop).")
        if not self.music.set_mode(cmd.args[0]):
            return CommandResult(False, "Usage: `!mode <seq|loop|random|rloop>`")
        return CommandResult(True, f"Playback mode set to `{self.music.mode}`.")

    async def _cmd_album(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        q = cmd.raw_args.strip().lower()
        if not q:
            return CommandResult(False, "Usage: `!album <album name>`")
        matches = [t for t in self.library.tracks if q in t.album.lower() and not self.db.is_blacklisted(t.track_key)]
        if not matches:
            return CommandResult(False, f"No local tracks found for album `{cmd.raw_args}`.")
        self._clear_alone_and_manual_stop()
        loaded = 0
        for idx, t in enumerate(matches[:50]):
            copy_t = Track(
                track_key=t.track_key,
                platform=t.platform,
                source=t.source,
                title=t.title,
                artist=t.artist,
                album=t.album,
                genre=t.genre,
                duration_sec=t.duration_sec,
                requested_by=ident.name,
                bpm=t.bpm,
                musical_key=t.musical_key,
            )
            ok, _ = await self.music.enqueue(copy_t, play_now=(idx == 0 and self.music.current is None))
            if ok:
                loaded += 1
        return CommandResult(loaded > 0, f"Queued {loaded} track(s) matching album `{cmd.raw_args}`.")

    async def _cmd_artist(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        q = cmd.raw_args.strip().lower()
        if not q:
            return CommandResult(False, "Usage: `!artist <artist name>`")
        matches = [t for t in self.library.tracks if q in t.artist.lower() and not self.db.is_blacklisted(t.track_key)]
        if not matches:
            return CommandResult(False, f"No local tracks found for artist `{cmd.raw_args}`.")
        self._clear_alone_and_manual_stop()
        loaded = 0
        for idx, t in enumerate(matches[:50]):
            copy_t = Track(
                track_key=t.track_key,
                platform=t.platform,
                source=t.source,
                title=t.title,
                artist=t.artist,
                album=t.album,
                genre=t.genre,
                duration_sec=t.duration_sec,
                requested_by=ident.name,
                bpm=t.bpm,
                musical_key=t.musical_key,
            )
            ok, _ = await self.music.enqueue(copy_t, play_now=(idx == 0 and self.music.current is None))
            if ok:
                loaded += 1
        return CommandResult(loaded > 0, f"Queued {loaded} track(s) matching artist `{cmd.raw_args}`.")

    async def _cmd_unrate(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not self.music.current:
            return CommandResult(False, "No track is currently playing.")
        removed = self.db.unrate_track(self.music.current.track_key, ident.uid or ident.name)
        if not removed:
            return CommandResult(False, "You had not rated the current track.")
        return CommandResult(True, f"Removed your rating for **{self.music.current.title}**.")

    async def _cmd_vote(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not self.music.current:
            return CommandResult(False, "No track is currently playing to vote-skip.")
        eligible = 1
        if self.ipc.connected and self.ipc.ts_connected and self.ipc.ts_channel_id > 0:
            clients = await self.ipc.list_clients()
            humans = [
                c
                for c in clients
                if int(c.get("client_type", 0)) == 0
                and int(c.get("id", 0)) != self.ipc.ts_client_id
                and int(c.get("channel_id", 0)) == self.ipc.ts_channel_id
            ]
            eligible = max(1, len(humans))
        passed, votes, needed = self.music.register_skip_vote(ident.uid or ident.name, eligible)
        if passed:
            nxt = await self.music.play_next(force_skip=True)
            if nxt:
                return CommandResult(True, f"Vote-skip passed ({votes}/{needed}) -> Now playing: **{nxt.title}**")
            return CommandResult(True, f"Vote-skip passed ({votes}/{needed}). Queue is now empty.")
        return CommandResult(True, f"Vote to skip recorded ({votes}/{needed} needed).")

    async def _cmd_karaoke(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        active = await self.music.toggle_karaoke()
        return CommandResult(
            True,
            "Karaoke duck mode ON (music attenuated to 35% for live vocals)." if active else "Karaoke duck mode OFF.",
        )

    async def _cmd_test(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        diag = self.voice.diagnostics()
        spoke = await self.voice.speak("Audio check. Colonel Moneypenny standing by.")
        return CommandResult(
            True,
            f"Voice test: {'played' if spoke else 'queued/unavailable'} | mode={diag.get('mode')} | "
            f"piper={diag.get('piper_loaded')} | silero={diag.get('silero_onnx_loaded')}",
        )

    async def _cmd_saveyt(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        target: Track | str | None = cmd.raw_args.strip() if cmd.raw_args.strip() else self.music.current
        if not target:
            return CommandResult(False, "Usage: `!saveyt <video_id_or_url>` (or play a YouTube track first).")
        saved = await self.music.save_youtube_track(target)
        if saved is None:
            return CommandResult(False, "Failed to download YouTube track into library.")
        await asyncio.to_thread(self.library.scan)
        return CommandResult(True, f"Saved YouTube track locally as `{saved.name}`.")

    async def _cmd_tags(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        args = list(cmd.args)
        if not args or args[0].lower() == "show":
            key = args[1] if len(args) >= 2 else (self.music.current.track_key if self.music.current else "")
            if not key:
                return CommandResult(False, "Usage: `!tags [show <track_key>]` or `!tags set [current|<key>] k=v ...`")
            row = self.db.get_track_tags(key)
            if not row:
                return CommandResult(True, f"No tags stored for `{key}`.")
            return CommandResult(
                True,
                f"Tags for `{key}`: genre={row.get('genre') or '-'}, subgenre={row.get('subgenre') or '-'}, "
                f"mood={row.get('mood') or '-'}, bpm={row.get('bpm') or '-'}, "
                f"key={row.get('musical_key') or '-'}, bumper={int(row.get('bumper') or 0)}",
            )
        if args[0].lower() == "set" and len(args) >= 2:
            idx = 1
            if "=" in args[1]:
                if not self.music.current:
                    return CommandResult(False, "No active track; pass `<track_key>` before `key=value`.")
                key = self.music.current.track_key
            else:
                key = self.music.current.track_key if args[1].lower() == "current" and self.music.current else args[1]
                idx = 2
            existing = self.db.get_track_tags(key) or {}
            genre = existing.get("genre")
            subgenre = existing.get("subgenre")
            mood = existing.get("mood")
            bpm = existing.get("bpm")
            musical_key = existing.get("musical_key")
            bumper = bool(existing.get("bumper"))
            for tok in args[idx:]:
                if "=" not in tok:
                    continue
                k, v = tok.split("=", 1)
                kl = k.strip().lower()
                vs = v.strip()
                if kl == "genre":
                    genre = vs
                elif kl == "subgenre":
                    subgenre = vs
                elif kl == "mood":
                    mood = vs
                elif kl == "bpm":
                    bpm = int(float(vs)) if vs else None
                elif kl in ("key", "musical_key"):
                    musical_key = vs
                elif kl == "bumper":
                    bumper = vs.lower() in ("1", "true", "yes", "on")
            self.db.upsert_track_tags(
                key,
                genre=genre,
                subgenre=subgenre,
                mood=mood,
                bpm=bpm,
                musical_key=musical_key,
                bumper=bumper,
            )
            return CommandResult(True, f"Updated tags for `{key}`.")
        return CommandResult(
            False,
            "Usage: `!tags [show <track_key>]` or "
            "`!tags set [current|<key>] genre=.. mood=.. bpm=.. key=.. bumper=0|1`",
        )

    async def _cmd_stop(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        self._cancel_alone_stop_task()
        self._radio_paused_alone = False
        self._alone_last_track = None
        self._user_stopped_radio = True
        await self.music.stop()
        await self.voice.interrupt()
        return CommandResult(True, "Playback stopped and queue cleared.")

    async def _cmd_pause(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        self._cancel_alone_stop_task()
        self._radio_paused_alone = False
        if await self.music.pause():
            return CommandResult(True, "Playback paused.")
        return CommandResult(False, "Nothing is currently playing.")

    async def _cmd_resume(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        self._clear_alone_and_manual_stop()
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

        if sub == "delete" and len(cmd.args) >= 2:
            name = " ".join(cmd.args[1:])
            if self.db.delete_playlist(name):
                return CommandResult(True, f"Deleted playlist `{name}`.")
            return CommandResult(False, f"Playlist `{name}` not found.")

        if sub == "show" and len(cmd.args) >= 2:
            name = " ".join(cmd.args[1:])
            pl = self.db.get_playlist_by_name(name)
            if not pl:
                return CommandResult(False, f"Playlist `{name}` not found.")
            tracks = self.db.get_playlist_tracks(int(pl["id"]))
            if not tracks:
                return CommandResult(True, f"Playlist `{pl['name']}` is empty.")
            lines = [f"{int(t['position']) + 1}. {t['title']} ({t['platform']})" for t in tracks[:20]]
            return CommandResult(True, f"Playlist **{pl['name']}**:\n" + "\n".join(lines))

        if sub == "add" and len(cmd.args) >= 2:
            pl_name = cmd.args[1]
            pl = self.db.get_playlist_by_name(pl_name)
            pl_id = self.db.create_playlist(pl_name, created_by=ident.name) if not pl else int(pl["id"])
            query = " ".join(cmd.args[2:]).strip()
            if query:
                targets = await self._resolve_single_or_collection(query, ident)
            else:
                targets = [self.music.current] if self.music.current else []
            if not targets:
                return CommandResult(
                    False,
                    "Specify a track (`!playlist add <playlist> <query>`) or play a track first.",
                )
            if len(targets) == 1:
                t = targets[0]
                pos = self.db.add_playlist_track(
                    pl_id, t.track_key, t.title, t.artist, t.platform, t.source
                )
                return CommandResult(True, f"Added **{t.title}** to `{pl_name}` (#{pos + 1}).")
            for t in targets:
                self.db.add_playlist_track(pl_id, t.track_key, t.title, t.artist, t.platform, t.source)
            return CommandResult(True, f"Added {len(targets)} track(s) to `{pl_name}`.")

        if sub in ("remove", "rm") and len(cmd.args) >= 3:
            pl_name = cmd.args[1]
            pl = self.db.get_playlist_by_name(pl_name)
            if not pl:
                return CommandResult(False, f"Playlist `{pl_name}` not found.")
            target_ref = " ".join(cmd.args[2:])
            if self.db.remove_playlist_track(int(pl["id"]), target_ref):
                return CommandResult(True, f"Removed `{target_ref}` from `{pl['name']}`.")
            return CommandResult(False, f"No matching track `{target_ref}` in `{pl['name']}`.")

        if sub == "play" and len(cmd.args) >= 2:
            if self.rights.effective_role(ident) < Role.DJ:
                return CommandResult(False, "Denied: `!playlist play` requires role `dj`.")
            name = " ".join(cmd.args[1:])
            pl = self.db.get_playlist_by_name(name)
            if not pl:
                return CommandResult(False, f"Playlist `{name}` not found.")
            tracks = self.db.get_playlist_tracks(int(pl["id"]))
            if not tracks:
                return CommandResult(False, f"Playlist `{pl['name']}` is empty.")
            self._clear_alone_and_manual_stop()
            loaded = 0
            for idx, row in enumerate(tracks):
                t = Track(
                    track_key=row["track_key"],
                    platform=row["platform"],
                    source=row["source"],
                    title=row["title"],
                    artist=row["artist"],
                    requested_by=ident.name,
                )
                ok, _ = await self.music.enqueue(t, play_now=(idx == 0 and self.music.current is None))
                if ok:
                    loaded += 1
            return CommandResult(True, f"Loaded {loaded} tracks from `{pl['name']}`.")

        return CommandResult(
            False,
            "Usage: `!playlist [list | create <name> | show <name> | add <name> [track] | "
            "remove <name> <pos|title> | play <name> | delete <name>]`",
        )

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
        if cmd.args and cmd.args[0].lower() in ("remove", "rm", "del") and len(cmd.args) >= 2:
            target = " ".join(cmd.args[1:])
            removed = self.db.blacklist_remove_flexible(target)
            if not removed:
                return CommandResult(False, f"No blacklisted track matching `{target}`.")
            return CommandResult(True, f"Removed **{removed}** from blacklist.")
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
        await self.music.play_next(force_skip=True)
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
            self._clear_alone_and_manual_stop()
            updated = self.settings.model_copy(deep=True)
            updated.radio.enabled = True
            self.reload_settings(updated)
            if self.music.current is None:
                await self._fill_radio_when_ready()
            self._schedule_hud_sync()
            if self._radio_paused_alone:
                return CommandResult(
                    True,
                    f"Radio ON ({self.settings.radio.station_name}) — "
                    "standing by until someone joins a non-AFK channel.",
                )
            return CommandResult(True, f"Radio ON ({self.settings.radio.station_name}).")
        if arg in ("off", "stop"):
            updated = self.settings.model_copy(deep=True)
            updated.radio.enabled = False
            self.reload_settings(updated)
            self._schedule_hud_sync()
            return CommandResult(True, "Radio OFF.")
        if arg in ("ops", "profile"):
            if len(cmd.args) < 2:
                names = ", ".join(sorted(self.settings.radio.profiles.keys()))
                return CommandResult(
                    True,
                    f"Active profile: `{self.settings.radio.active_profile or 'none'}` | "
                    f"Available: {names} (or `clear`).",
                )
            pname = cmd.args[1].strip().lower()
            updated = self.settings.model_copy(deep=True)
            self.radio.settings = updated.radio
            if not self.radio.apply_profile(pname):
                self.radio.settings = self.settings.radio
                names = ", ".join(sorted(self.settings.radio.profiles.keys()))
                return CommandResult(False, f"Unknown radio profile `{pname}`. Available: {names}, clear.")
            self.reload_settings(updated)
            self._schedule_hud_sync()
            if pname in ("off", "clear", "none"):
                return CommandResult(True, "Radio profile cleared.")
            return CommandResult(True, f"Radio profile set to `{pname}`.")
        st = self.radio.status()
        return CommandResult(
            True,
            f"Radio: {'ON' if st['enabled'] else 'off'} | Station: {st['station_name']} "
            f"| Profile: {st['active_profile'] or 'default'} | Bumpers: {st['bumper_tracks']} "
            f"| Library: {st['library_count']} tracks | Harmonic: {st['harmonic_mixing']}",
        )

    async def _cmd_skills(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        sub = cmd.args[0].lower() if cmd.args else "list"
        if sub == "reload":
            if self.rights.effective_role(ident) < Role.ADMIN:
                return CommandResult(False, "Denied: `!skills reload` requires role `admin`.")
            report = self.skills.reload()
            self.events.publish(
                "activity",
                {"kind": "skills", "msg": f"Reloaded {len(report.loaded)} operator skill(s)"},
            )
            names = ", ".join(f"!{s.name}" for s in report.loaded) or "none"
            dropped_part = f" | Dropped: {', '.join(report.dropped)}" if report.dropped else ""
            return CommandResult(
                True,
                f"Reloaded {len(report.loaded)} operator skill(s) ({names}){dropped_part}.",
            )

        if sub == "show" and len(cmd.args) >= 2:
            skill = self.skills.get(cmd.args[1])
            if skill is None:
                return CommandResult(False, f"Skill `{cmd.args[1]}` not found.")
            allowed, reason = self.rights.check_command(skill.name, ident, default_role=skill.min_role)
            if not allowed:
                return CommandResult(False, reason)
            tools_desc = (
                ", ".join(sorted(skill.allowed_commands))
                if skill.allowed_commands is not None
                else "all safe tools"
            )
            aliases_desc = ", ".join(f"!{a}" for a in skill.aliases) if skill.aliases else "none"
            preview = skill.body[:600] + ("..." if len(skill.body) > 600 else "")
            return CommandResult(
                True,
                f"**!{skill.name}** (`{skill.filename}`) | Role: `{skill.min_role.name.lower()}` "
                f"| Aliases: {aliases_desc} | Tools: {tools_desc} | maxSteps: {skill.max_steps}\n{preview}",
            )

        visible = self.skills.list_for_role(self.rights.effective_role(ident))
        if not visible:
            return CommandResult(
                True,
                f"No operator skills loaded from `{self.skills.skills_dir}`. "
                "Place `.md` files there and run `!skills reload`.",
            )
        lines = []
        for s in visible:
            alias_part = f" ({', '.join(f'!{a}' for a in s.aliases)})" if s.aliases else ""
            lines.append(f"- `!{s.name}`{alias_part} [{s.min_role.name.lower()}]: {s.description}")
        return CommandResult(True, "Operator skills:\n" + "\n".join(lines))

    async def _dispatch_skill_command(self, cmd: ParsedCommand, ident: Identity) -> CommandResult | None:
        skill = self.skills.get(cmd.name)
        if skill is None:
            return None
        allowed, reason = self.rights.check_command(skill.name, ident, default_role=skill.min_role)
        if not allowed:
            return CommandResult(False, reason)
        return await self._run_skill_turn(skill, cmd.raw_args, ident)

    async def _run_skill_turn(self, skill: OperatorSkill, raw_args: str, ident: Identity) -> CommandResult:
        fresh = "--fresh" in raw_args
        cleaned_args = raw_args.replace("--fresh", "").strip()
        prompt = cleaned_args or f"Execute the operator skill `!{skill.name}` according to its instructions."
        rag_query = f"{skill.name.replace('-', ' ')} {cleaned_args}".strip()
        context = await self._gather_ai_context(rag_query, ident, include_packed_skills=False)
        context.insert(
            0,
            f"[Active Operator Skill: !{skill.name}]\n"
            f"Follow these operator skill instructions strictly:\n\n{skill.body}",
        )
        if skill.analyst:
            scoped_disposer = None
        else:
            effective_allowed = (
                skill.allowed_commands
                if skill.allowed_commands is not None
                else (None if skill.min_role >= Role.ADMIN else frozenset(LLM_SAFE_COMMANDS))
            )
            scoped_disposer = self.disposer.scoped(allowed_commands=effective_allowed, max_calls=skill.max_steps)
        reply = await self.llm.chat(
            prompt,
            session_key=f"{ident.uid or ident.name}:skill:{skill.name}",
            context_blocks=context,
            analyst=skill.analyst,
            fresh=fresh,
            disposer=scoped_disposer,
            caller=ident,
        )
        return CommandResult(True, reply, speak=True)

    async def _cmd_ask(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        return await self._run_ai_turn(cmd.raw_args, ident, analyst=False)

    async def _cmd_analyst(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        return await self._run_ai_turn(cmd.raw_args, ident, analyst=True)

    async def _cmd_valheim_mods(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        reply = await self.valheim.query_mods(cmd.raw_args)
        ok = not reply.startswith("Valheim server directory ")
        return CommandResult(ok, reply, speak=ok)

    async def _gather_ai_context(
        self,
        prompt: str,
        ident: Identity,
        *,
        include_packed_skills: bool = True,
    ) -> list[str]:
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
        if include_packed_skills:
            packed = self.skills.packed_prompt_block(self.rights.effective_role(ident))
            if packed:
                context.append(packed)
        return context

    async def _run_ai_turn(self, raw_prompt: str, ident: Identity, *, analyst: bool) -> CommandResult:
        if not raw_prompt.strip():
            return CommandResult(False, "Provide a question after `!ask` or `!analyst`.")
        fresh = "--fresh" in raw_prompt
        prompt = raw_prompt.replace("--fresh", "").strip()
        context = await self._gather_ai_context(prompt, ident)
        reply = await self.llm.chat(
            prompt,
            session_key=f"{ident.uid or ident.name}:{'analyst' if analyst else 'chat'}",
            context_blocks=context,
            analyst=analyst,
            fresh=fresh,
            disposer=None if analyst else self.disposer,
            caller=ident,
        )
        return CommandResult(True, reply, speak=True)

    async def _stream_ai_turn(self, raw_prompt: str, ident: Identity, *, analyst: bool) -> AsyncIterator[str]:
        fresh = "--fresh" in raw_prompt
        prompt = raw_prompt.replace("--fresh", "").strip()
        context = await self._gather_ai_context(prompt, ident)
        async for piece in self.llm.chat_stream(
            prompt,
            session_key=f"{ident.uid or ident.name}:{'analyst' if analyst else 'chat'}",
            context_blocks=context,
            analyst=analyst,
            fresh=fresh,
            disposer=None if analyst else self.disposer,
            caller=ident,
        ):
            yield piece

    async def _cmd_newchat(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        key = ident.uid or ident.name
        self.llm.memory.reset(f"{key}:chat")
        self.llm.memory.reset(f"{key}:analyst")
        for skill in self.skills.list_all():
            self.llm.memory.reset(f"{key}:skill:{skill.name}")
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

    async def _cmd_doctrine_search(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        query = cmd.raw_args.strip()
        if not query:
            return CommandResult(False, "Usage: `!doctrine_search <query>`")
        hits = await self.doctrine.search(query, ident, top_k=4)
        if not hits:
            return CommandResult(True, f"No accessible doctrine matches for `{query}`.")
        blocks = [
            f"[{h.payload['source']} — {h.payload['heading']}] {h.payload['content'].strip()}"
            for h in hits
        ]
        return CommandResult(True, "\n\n".join(blocks))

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
        mem_id = self.db.add_user_memory(
            ident.uid or ident.name, cmd.raw_args, embedding=vecs[0] if vecs else None
        )
        return CommandResult(True, f"Noted and stored in your personal memory (#{mem_id}).")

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
        return CommandResult(True, "\n".join(f"- [#{r['id']}] {r['fact']}" for r in rows))

    async def _cmd_forget(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!forget <id|query|all>` or `!forget kg <id|query>`")
        if cmd.args[0].lower() == "kg" and len(cmd.args) >= 2:
            allowed, reason = self.rights.check_command("analyst", ident)
            if not allowed:
                return CommandResult(False, reason)
            target = " ".join(cmd.args[1:])
            removed = self.db.delete_kg_fact(target)
            return CommandResult(True, f"Removed {removed} KG fact(s) matching `{target}`.")
        removed = self.db.delete_user_memory(ident.uid or ident.name, cmd.raw_args)
        return CommandResult(True, f"Removed {removed} personal memory entry(s).")

    async def _cmd_kg(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            rows = self.db.search_kg_facts("", limit=8)
            if not rows:
                return CommandResult(True, "Knowledge graph is empty.")
            return CommandResult(True, "\n".join(f"- [#{r['id']}] **{r['subject']}**: {r['fact']}" for r in rows))
        if cmd.args[0].lower() == "add" and len(cmd.args) >= 3:
            subject = cmd.args[1]
            rest = list(cmd.args[2:])
            valid_until: str | None = None
            valid_from: str | None = None
            filtered_words: list[str] = []
            for w in rest:
                if w.startswith("until="):
                    valid_until = w.split("=", 1)[1].strip() or None
                elif w.startswith("from="):
                    valid_from = w.split("=", 1)[1].strip() or None
                else:
                    filtered_words.append(w)
            fact = " ".join(filtered_words).strip()
            if not fact:
                return CommandResult(False, "Usage: `!kg add <subject> <fact> [from=YYYY-MM-DD] [until=YYYY-MM-DD]`")
            vecs = await self.llm.embed([f"{subject}: {fact}"])
            fid = self.db.add_kg_fact(
                subject,
                fact,
                valid_from=valid_from,
                valid_until=valid_until,
                created_by_uid=ident.uid,
                embedding=vecs[0] if vecs else None,
            )
            return CommandResult(True, f"Recorded KG fact #{fid} under **{subject}**.")
        vecs = await self.llm.embed([cmd.raw_args])
        rows = self.db.search_kg_facts(cmd.raw_args, query_embedding=vecs[0] if vecs else None, limit=8)
        if not rows:
            return CommandResult(True, f"No KG facts matching `{cmd.raw_args}`.")
        return CommandResult(True, "\n".join(f"- [#{r['id']}] **{r['subject']}**: {r['fact']}" for r in rows))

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

    async def _cmd_op(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        sub = cmd.args[0].lower() if cmd.args else "status"
        if sub == "start":
            name = " ".join(cmd.args[1:]).strip() or "Org Operation"
            op = self.ops_scribe.start(name, commander=ident.name)
            self._schedule_hud_sync()
            return CommandResult(
                True,
                f"Ops Scribe ACTIVE for **{op.name}** (Commander: {op.commander}). "
                "Recording per-speaker Whisper comms; use `!op note <text>` or `!op end`.",
            )
        if sub == "note" and len(cmd.args) >= 2:
            note = " ".join(cmd.args[1:])
            if not self.ops_scribe.add_note(ident.name, note):
                return CommandResult(False, "No active operation. Start one first with `!op start <name>`.")
            self._schedule_hud_sync()
            return CommandResult(True, f"Logged op marker: {note}")
        if sub in ("end", "stop", "finish"):
            if not self.ops_scribe.is_recording:
                return CommandResult(False, "No active operation is currently recording.")
            report = await self.ops_scribe.finish_and_export(
                llm=self.llm,
                doctrine=self.doctrine,
                exports_dir=self.paths.exports_dir,
            )
            self._schedule_hud_sync()
            pdf_msg = f" + exported `{report['pdf']}`" if report.get("pdf") else ""
            return CommandResult(
                True,
                f"Operation **{report['name']}** complete ({report['entries']} comms logged). "
                f"Indexed AAR at `{report['doctrine_source']}` ({report['chunks']} chunks){pdf_msg}.",
                data=report,
            )
        if sub == "broadcast" and len(cmd.args) >= 2:
            msg = " ".join(cmd.args[1:]).strip()
            if self.ops_scribe.is_recording:
                self.ops_scribe.add_note(ident.name, f"[BROADCAST] {msg}")
            sent = await self.ipc.send_chat(f"[OP BROADCAST] {msg}", target="server")
            return CommandResult(sent, f"Broadcasted op alert: {msg}" if sent else "Failed to send server broadcast.")
        st = self.ops_scribe.status_summary()
        if not st["active"]:
            return CommandResult(True, "Ops Scribe idle. Start recording with `!op start <operation name>`.")
        return CommandResult(
            True,
            f"Active Op: **{st['name']}** | Commander: {st['commander']} | "
            f"Elapsed: {st['elapsed_min']} min | Logged comms: {st['entries']}",
        )

    async def _cmd_clients(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        clients = await self.ipc.list_clients()
        channels = await self.ipc.list_channels()
        ch_names = {int(ch.get("id", 0)): str(ch.get("name") or f"#{ch.get('id')}") for ch in channels}
        q = cmd.raw_args.strip().lower()
        humans = [c for c in clients if int(c.get("client_type", 0)) == 0]
        if q:
            humans = [
                c
                for c in humans
                if q in str(c.get("nickname") or "").lower()
                or q == str(c.get("id") or "")
                or q in str(c.get("uid") or "").lower()
            ]
        if not humans:
            return CommandResult(True, f"No online clients matching `{cmd.raw_args}`." if q else "No online clients.")
        lines: list[str] = []
        for c in humans[:30]:
            cid = int(c.get("channel_id", 0))
            ch_label = f"{ch_names.get(cid, f'#{cid}')} (#{cid})" if cid else "unknown"
            groups = ", ".join(str(g) for g in (c.get("server_groups") or [])) or "none"
            lines.append(f"- {c.get('nickname', '?')} (#{c.get('id', '?')}) | {ch_label} | groups: {groups}")
        return CommandResult(True, "Online TeamSpeak clients:\n" + "\n".join(lines))

    async def _cmd_channels(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        channels = await self.ipc.list_channels()
        clients = await self.ipc.list_clients()
        counts: dict[int, int] = {}
        for c in clients:
            if int(c.get("client_type", 0)) == 0:
                cid = int(c.get("channel_id", 0))
                if cid > 0:
                    counts[cid] = counts.get(cid, 0) + 1
        q = cmd.raw_args.strip().lower()
        if q:
            channels = [ch for ch in channels if q in str(ch.get("name") or "").lower() or q == str(ch.get("id") or "")]
        if not channels:
            msg = f"No channels matching `{cmd.raw_args}`." if q else "No TeamSpeak channels found."
            return CommandResult(True, msg)
        lines = [
            f"- {ch.get('name', '?')} (#{ch.get('id', '?')}) | {counts.get(int(ch.get('id', 0)), 0)} user(s)"
            for ch in channels[:40]
        ]
        return CommandResult(True, "TeamSpeak channels:\n" + "\n".join(lines))

    async def _cmd_whisper(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(
                False,
                "Usage: `!whisper <clear|all|channel <id...>|client <id|nick...>|group <sgid>>`",
            )
        sub = cmd.args[0].lower()
        if sub in ("clear", "off", "stop", "none"):
            ok = await self.ipc.clear_whisper_target()
            return CommandResult(
                ok,
                "Voice whisper target cleared (back to channel TX)." if ok else "Media IPC offline.",
            )
        if sub == "all":
            ok = await self.ipc.set_whisper_target(all_clients=True)
            return CommandResult(ok, "Voice whisper target set to ALL clients." if ok else "Media IPC offline.")
        if sub in ("channel", "ch") and len(cmd.args) >= 2:
            cids = [int(a) for a in cmd.args[1:] if a.isdigit() and int(a) > 0]
            if not cids:
                return CommandResult(False, "Provide one or more numeric channel IDs.")
            ok = await self.ipc.set_whisper_target(channels=cids)
            return CommandResult(ok, f"Voice whisper target set to channel(s) {cids}." if ok else "Media IPC offline.")
        if sub in ("group", "sgid") and len(cmd.args) >= 2 and cmd.args[1].isdigit():
            sgid = int(cmd.args[1])
            ok = await self.ipc.set_whisper_target(server_group_id=sgid)
            return CommandResult(
                ok,
                f"Voice whisper target set to server group #{sgid}." if ok else "Media IPC offline.",
            )
        if sub in ("client", "cl") and len(cmd.args) >= 2:
            clients = await self.ipc.list_clients() if self.ipc.connected else []
            resolved_ids: list[int] = []
            for tok in cmd.args[1:]:
                if tok.isdigit() and int(tok) > 0:
                    resolved_ids.append(int(tok))
                else:
                    match = next((c for c in clients if str(c.get("nickname", "")).lower() == tok.lower()), None)
                    if match and match.get("id"):
                        resolved_ids.append(int(match["id"]))
            if not resolved_ids:
                return CommandResult(False, "No matching client IDs or nicknames found.")
            ok = await self.ipc.set_whisper_target(clients=resolved_ids)
            return CommandResult(
                ok,
                f"Voice whisper target set to client(s) {resolved_ids}." if ok else "Media IPC offline.",
            )
        return CommandResult(
            False,
            "Usage: `!whisper <clear|all|channel <id...>|client <id|nick...>|group <sgid>>`",
        )

    async def _cmd_follow(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        clients = await self.ipc.list_clients()
        invoker = next((c for c in clients if int(c.get("id", -1)) == ident.client_id), None)
        if not invoker or not invoker.get("channel_id"):
            return CommandResult(False, "Could not locate your current TeamSpeak channel.")
        cid = int(invoker["channel_id"])
        if cid == self.ipc.ts_channel_id:
            return CommandResult(True, "Already in your channel.")
        if hasattr(self.ipc, "join_channel_rpc"):
            ok, err = await self.ipc.join_channel_rpc(channel_id=cid)
        else:
            ok = await self.ipc.join_channel(channel_id=cid)
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to move to channel #{cid}: {err}")
        return CommandResult(True, f"Moved to channel #{cid}.")

    async def _cmd_move(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!move <channel name or id>`")
        target_raw = cmd.raw_args.strip()
        if target_raw.lstrip("#").isdigit():
            cid = int(target_raw.lstrip("#"))
            if hasattr(self.ipc, "join_channel_rpc"):
                ok, err = await self.ipc.join_channel_rpc(channel_id=cid)
            else:
                ok = await self.ipc.join_channel(channel_id=cid)
                err = "Media IPC offline."
        elif hasattr(self.ipc, "join_channel_rpc"):
            ok, err = await self.ipc.join_channel_rpc(channel_name=target_raw)
        else:
            ok = await self.ipc.join_channel(channel_name=target_raw)
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to join channel `{target_raw}`: {err}")
        return CommandResult(True, f"Moved to channel `{target_raw}`.")

    async def _cmd_moveclient(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            return CommandResult(False, "Usage: `!moveclient <nickname> <channel name or id>`")
        nick = cmd.args[0]
        chan_query = " ".join(cmd.args[1:])
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, nick, self_client_id=self.ipc.ts_client_id, exclude_self=True
        )
        if target is None:
            return CommandResult(False, c_err)
        channels = await self.ipc.list_channels()
        ch, ch_err = resolve_ts_channel_target(channels, chan_query)
        if ch is None:
            return CommandResult(False, ch_err)
        target_cid = int(ch["id"])
        if hasattr(self.ipc, "move_client_rpc"):
            ok, err = await self.ipc.move_client_rpc(int(target["id"]), target_cid)
        else:
            ok = await self.ipc.move_client(int(target["id"]), target_cid)
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to move {target['nickname']}: {err}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} moved {target['nickname']} to {ch['name']} (#{target_cid})"},
        )
        return CommandResult(True, f"Moved {target['nickname']} to {ch['name']} (#{target_cid}).")

    async def _cmd_moveall(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!moveall <target channel name or id>`")
        channels = await self.ipc.list_channels()
        ch, ch_err = resolve_ts_channel_target(channels, cmd.raw_args)
        if ch is None:
            return CommandResult(False, ch_err)
        target_cid = int(ch["id"])
        clients = await self.ipc.list_clients()
        moved = 0
        errors: list[str] = []
        for c in clients:
            if (
                int(c.get("client_type", 0)) == 0
                and int(c.get("id", 0)) != self.ipc.ts_client_id
                and int(c.get("channel_id", 0)) != target_cid
            ):
                if hasattr(self.ipc, "move_client_rpc"):
                    ok, err = await self.ipc.move_client_rpc(int(c["id"]), target_cid)
                else:
                    ok = await self.ipc.move_client(int(c["id"]), target_cid)
                    err = "Media IPC offline."
                if ok:
                    moved += 1
                else:
                    errors.append(f"{c.get('nickname', '?')}: {err}")
        if moved == 0 and errors:
            return CommandResult(False, f"Moveall failed: {'; '.join(errors[:3])}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} moved {moved} user(s) to {ch['name']} (#{target_cid})"},
        )
        err_suffix = f" ({len(errors)} failed)" if errors else ""
        return CommandResult(True, f"Moved {moved} user(s) to {ch['name']} (#{target_cid}){err_suffix}.")

    async def _cmd_kick(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!kick <nickname> [reason]`")
        nick = cmd.args[0]
        reason = " ".join(cmd.args[1:]) or "Kicked by Colonel Moneypenny"
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, nick, self_client_id=self.ipc.ts_client_id, exclude_self=True
        )
        if target is None:
            return CommandResult(False, c_err)
        if hasattr(self.ipc, "kick_client_rpc"):
            ok, err = await self.ipc.kick_client_rpc(int(target["id"]), reason, from_server=True)
        else:
            ok = await self.ipc.kick_client(int(target["id"]), reason)
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to kick {target['nickname']}: {err}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} kicked {target['nickname']} ({reason})"},
        )
        return CommandResult(True, f"Kicked {target['nickname']} from server ({reason}).")

    async def _cmd_channelkick(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!channelkick <nickname> [reason]`")
        nick = cmd.args[0]
        reason = " ".join(cmd.args[1:]) or "Kicked from channel by Colonel Moneypenny"
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, nick, self_client_id=self.ipc.ts_client_id, exclude_self=True
        )
        if target is None:
            return CommandResult(False, c_err)
        if hasattr(self.ipc, "kick_client_rpc"):
            ok, err = await self.ipc.kick_client_rpc(int(target["id"]), reason, from_server=False)
        else:
            ok = await self.ipc.kick_client(int(target["id"]), reason)
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to channel-kick {target['nickname']}: {err}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} channel-kicked {target['nickname']} ({reason})"},
        )
        return CommandResult(True, f"Kicked {target['nickname']} from channel ({reason}).")

    async def _cmd_ban(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.args:
            return CommandResult(False, "Usage: `!ban <nickname|uid> [duration: 15m|2h|7d|perm] [reason]`")
        raw_target = cmd.args[0].strip()
        duration_secs = 0
        reason_start = 1
        if len(cmd.args) >= 2:
            parsed_dur = parse_ban_duration(cmd.args[1])
            if parsed_dur is not None:
                duration_secs = parsed_dur
                reason_start = 2
        reason = " ".join(cmd.args[reason_start:]).strip() or "Banned by Colonel Moneypenny"

        lookup_target = raw_target[4:].strip() if raw_target.lower().startswith("uid:") else raw_target
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, lookup_target, self_client_id=self.ipc.ts_client_id, exclude_self=True
        )
        ban_label = ""
        if target is not None:
            ban_label = str(target["nickname"])
            ok, err, ban_id = await self.ipc.ban_client_rpc(
                client_id=int(target["id"]),
                duration_seconds=duration_secs,
                reason=reason,
            )
        elif (
            raw_target.lower().startswith("uid:")
            or (len(lookup_target) >= 20 and lookup_target.endswith("="))
        ) and "not found online" in c_err:
            uid_val = lookup_target
            if not uid_val:
                return CommandResult(False, "Usage: `!ban <nickname|uid> [duration: 15m|2h|7d|perm] [reason]`")
            ban_label = f"uid:{uid_val}"
            ok, err, ban_id = await self.ipc.ban_client_rpc(
                uid=uid_val,
                duration_seconds=duration_secs,
                reason=reason,
            )
        else:
            return CommandResult(False, c_err)

        if not ok:
            return CommandResult(False, f"Failed to ban {ban_label}: {err}")
        dur_text = format_ban_duration(duration_secs)
        id_suffix = f" [ban #{ban_id}]" if ban_id is not None else ""
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} banned {ban_label} {dur_text} ({reason}){id_suffix}"},
        )
        return CommandResult(True, f"Banned {ban_label} {dur_text} ({reason}){id_suffix}.")

    async def _cmd_banlist(self, _cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        ok, bans, err = await self.ipc.list_bans()
        if not ok:
            return CommandResult(False, f"Failed to fetch ban list: {err}")
        if not bans:
            return CommandResult(True, "No active TeamSpeak bans.")
        lines: list[str] = []
        for b in bans[:25]:
            who = b.get("last_nickname") or b.get("name") or b.get("uid") or b.get("ip") or "unknown"
            dur = format_ban_duration(int(b.get("duration") or 0))
            reason = b.get("reason") or "no reason"
            lines.append(f"- #{b.get('ban_id', '?')}: {who} | {dur} | {reason}")
        return CommandResult(True, "Active TeamSpeak bans:\n" + "\n".join(lines))

    async def _cmd_unban(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!unban <ban_id|uid|nickname|track_key_or_title>`")
        q = cmd.raw_args.strip()
        removed = self.db.blacklist_remove_flexible(q)
        if removed:
            return CommandResult(True, f"Removed **{removed}** from blacklist.")
        q_num = q.lstrip("#")
        ban_id: int | None = None
        if q_num.isdigit():
            ban_id = int(q_num)
        else:
            ok, bans, err = await self.ipc.list_bans()
            if not ok:
                return CommandResult(False, f"Failed to fetch ban list: {err}")
            q_low = q.lower()
            exact_uid = [b for b in bans if str(b.get("uid") or "") == q]
            if len(exact_uid) == 1:
                ban_id = int(exact_uid[0]["ban_id"])
            else:
                matches = [
                    b
                    for b in bans
                    if q_low in str(b.get("last_nickname") or "").lower()
                    or q_low in str(b.get("name") or "").lower()
                    or q_low == str(b.get("uid") or "").lower()
                ]
                if not matches:
                    return CommandResult(False, f"No active ban or blacklisted track matching `{q}`.")
                if len(matches) > 1:
                    sample = ", ".join(
                        f"#{m.get('ban_id')} ({m.get('last_nickname') or m.get('uid') or '?'})"
                        for m in matches[:6]
                    )
                    return CommandResult(False, f"Ambiguous ban `{q}` matches: {sample}. Use `#ban_id`.")
                ban_id = int(matches[0]["ban_id"])

        ok, err = await self.ipc.unban_client_rpc(ban_id)
        if not ok:
            return CommandResult(False, f"Failed to remove ban #{ban_id}: {err}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} removed ban #{ban_id}"},
        )
        return CommandResult(True, f"Removed ban #{ban_id}.")

    async def _cmd_servergroup(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        groups = await self.ipc.list_server_groups()
        if not cmd.args or cmd.args[0].lower() == "list":
            if not groups:
                return CommandResult(True, "No TeamSpeak server groups returned.")
            lines = [f"- **{g.get('name', '?')}** (#{g.get('id', '?')})" for g in groups[:40]]
            return CommandResult(True, "TeamSpeak server groups:\n" + "\n".join(lines))

        sub = cmd.args[0].lower()
        if sub not in ("add", "remove", "del", "rm") or len(cmd.args) < 3:
            return CommandResult(
                False,
                "Usage: `!servergroup [list | add <nickname> <group> | remove <nickname> <group>]`",
            )
        is_add = sub == "add"
        nick = cmd.args[1]
        group_query = " ".join(cmd.args[2:]).strip()
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, nick, self_client_id=self.ipc.ts_client_id, exclude_self=(not is_add)
        )
        if target is None:
            return CommandResult(False, c_err)

        g_id_str = group_query.lstrip("#")
        matched_group: dict[str, Any] | None = None
        if g_id_str.isdigit():
            matched_group = next((g for g in groups if str(g.get("id")) == g_id_str), None)
            if matched_group is None and not groups:
                matched_group = {"id": g_id_str, "name": f"#{g_id_str}"}
        else:
            gq_low = group_query.lower()
            exact = [g for g in groups if str(g.get("name") or "").lower() == gq_low]
            if len(exact) == 1:
                matched_group = exact[0]
            else:
                partial = [g for g in groups if gq_low in str(g.get("name") or "").lower()]
                if len(partial) == 1:
                    matched_group = partial[0]
                elif len(partial) > 1:
                    sample = ", ".join(f"{g.get('name')} (#{g.get('id')})" for g in partial[:6])
                    return CommandResult(False, f"Ambiguous server group `{group_query}` matches: {sample}.")

        if matched_group is None:
            return CommandResult(False, f"Server group `{group_query}` not found.")

        sgid = int(matched_group["id"])
        ok, err = await self.ipc.modify_server_group_rpc(
            sgid,
            client_db_id=int(target.get("database_id") or 0),
            client_id=int(target["id"]),
            add=is_add,
        )
        if not ok:
            verb = "add" if is_add else "remove"
            return CommandResult(False, f"Failed to {verb} group `{matched_group['name']}`: {err}")
        action_word = "Added" if is_add else "Removed"
        prep = "to" if is_add else "from"
        self.events.publish(
            "activity",
            {
                "kind": "ts_admin",
                "msg": (
                    f"{ident.name}: {action_word} {target['nickname']} {prep} "
                    f"group {matched_group['name']} (#{sgid})"
                ),
            },
        )
        return CommandResult(True, f"{action_word} {target['nickname']} {prep} {matched_group['name']} (#{sgid}).")

    async def _cmd_broadcast(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        msg = cmd.raw_args.strip()
        if not msg:
            return CommandResult(False, "Usage: `!broadcast <message>`")
        if hasattr(self.ipc, "send_chat_rpc"):
            ok, err = await self.ipc.send_chat_rpc(msg, target="server")
        else:
            ok = await self.ipc.send_chat(msg, target="server")
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to send server broadcast: {err}")
        self.events.publish(
            "activity",
            {"kind": "ts_admin", "msg": f"{ident.name} broadcast: {msg[:120]}"},
        )
        return CommandResult(True, f"Broadcast sent to server: {msg}")

    async def _cmd_poke(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if len(cmd.args) < 2:
            return CommandResult(False, "Usage: `!poke <nickname> <message>`")
        nick = cmd.args[0]
        msg = " ".join(cmd.args[1:])
        clients = await self.ipc.list_clients()
        target, c_err = resolve_ts_client_target(
            clients, nick, self_client_id=self.ipc.ts_client_id, exclude_self=True
        )
        if target is None:
            return CommandResult(False, c_err)
        if hasattr(self.ipc, "send_chat_rpc"):
            ok, err = await self.ipc.send_chat_rpc(msg, target="poke", target_id=int(target["id"]))
        else:
            ok = await self.ipc.send_chat(msg, target="poke", target_id=int(target["id"]))
            err = "Media IPC offline."
        if not ok:
            return CommandResult(False, f"Failed to poke {target['nickname']}: {err}")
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
        sub = cmd.args[0].lower()
        if sub == "done" and len(cmd.args) >= 2 and cmd.args[1].isdigit():
            wo_id = int(cmd.args[1])
            if self.db.delete_work_order(wo_id):
                self._schedule_hud_sync()
                return CommandResult(True, f"Completed and removed Work Order #{wo_id}.")
            return CommandResult(False, f"Work Order #{wo_id} not found.")
        if sub == "clear":
            if self.rights.effective_role(ident) < Role.ADMIN:
                return CommandResult(False, "Denied: `!workorder clear` requires role `admin`.")
            count = self.db.clear_work_orders()
            self._schedule_hud_sync()
            return CommandResult(True, f"Cleared {count} work order(s).")
        qty = 1
        item_parts = cmd.args
        if cmd.args[-1].isdigit() and len(cmd.args) >= 2:
            qty = max(1, int(cmd.args[-1]))
            item_parts = cmd.args[:-1]
        item = " ".join(item_parts)
        wo_id = self.db.create_work_order(item, qty, [{"item": item, "qty": qty}], created_by=ident.name)
        self._schedule_hud_sync()
        return CommandResult(True, f"Created Work Order #{wo_id}: {qty}x {item}.")

    async def _cmd_trade(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if not cmd.raw_args:
            return CommandResult(False, "Usage: `!trade <commodity>` or `!trade routes [query]`")
        if cmd.args and cmd.args[0].lower() == "routes":
            q = " ".join(cmd.args[1:]).strip()
            res = await self.economy.lookup_trade_routes(q, limit=5)
            routes = res.get("routes") or []
            if not routes:
                return CommandResult(False, f"No trade routes available for `{q or 'all'}`.")
            lines = [
                f"- **{r['commodity']}**: {r['origin']} -> {r['destination']} "
                f"(buy {r['buy']:g}, sell {r['sell']:g}, +{r['profit_per_scu']:g}/SCU)"
                for r in routes
            ]
            return CommandResult(True, f"Top trade routes ({res['source']}):\n" + "\n".join(lines), data=res)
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
        if cmd.args and cmd.args[0].lower() == "specs" and len(cmd.args) >= 2:
            hull = " ".join(cmd.args[1:]).strip()
            specs = await self.economy.lookup_ship_specs(hull)
            if not specs:
                return CommandResult(False, f"No ship specs found for `{hull}`.")
            return CommandResult(
                True,
                f"**{specs['name']}** ({specs.get('manufacturer') or 'Unknown'}) | Role: {specs.get('role') or '-'} "
                f"| Cargo: {specs.get('cargo_scu')} SCU | Crew: {specs.get('crew_min')}-{specs.get('crew_max')} "
                f"| SCM: {specs.get('scm_speed')} | Shields: {specs.get('shield_hp')} | Hull: {specs.get('hull_hp')}",
                data=specs,
            )
        rows = self.db.list_fleet(cmd.raw_args or None)
        if not rows:
            return CommandResult(True, f"No org ships matching `{cmd.raw_args or 'all'}`.")
        lines = [
            f"- **{r['owner_name']}**: {r['qty']}x {r['ship_name']}" + (f" ({r['notes']})" if r["notes"] else "")
            for r in rows[:15]
        ]
        return CommandResult(True, "\n".join(lines))

    async def _cmd_crew(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        mission = cmd.raw_args.strip() or "combat"
        clients = await self.ipc.list_clients() if self.ipc.connected else []
        online = [
            str(c.get("nickname") or "")
            for c in clients
            if int(c.get("client_type", 0)) == 0 and int(c.get("id", 0)) != self.ipc.ts_client_id
        ]
        plan = plan_wing_composition(self.db, mission, online_nicknames=online)
        return CommandResult(plan["ok"], plan["summary"], data=plan)

    async def _cmd_patchdiff(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        res = await self.economy.run_patch_diff(patch_label=cmd.raw_args.strip(), llm=self.llm)
        if res["kg_facts_added"]:
            bullets = "\n".join(f"- {d['fact']}" for d in res["diffs"][:10])
            return CommandResult(
                True,
                f"Patch diff `{res['patch_label']}` recorded {res['kg_facts_added']} change(s) "
                f"(seeded {res['seeded']} new baseline(s)):\n{bullets}",
                data=res,
            )
        return CommandResult(
            True,
            f"Patch diff `{res['patch_label']}`: no shifts detected (seeded {res['seeded']} baseline(s)).",
            data=res,
        )

    async def _cmd_roast(self, cmd: ParsedCommand, _ident: Identity) -> CommandResult:
        if cmd.args and cmd.args[0].lower() == "status":
            st = self.roast.status_summary()
            return CommandResult(
                True,
                f"Roast status: {st['total_roasts']} delivered | Last target: {st['last_target'] or 'none'} "
                f"| Logged quotes: {st['quote_count']}",
                data=st,
            )
        reply = await self.roast.roast_target(cmd.raw_args)
        return CommandResult(True, reply, speak=True)

    async def _cmd_roast_optout(self, cmd: ParsedCommand, ident: Identity) -> CommandResult:
        opt_out = not (cmd.args and cmd.args[0].lower() in ("in", "off", "false"))
        self.db.set_roast_optout(ident.uid or ident.name, opt_out)
        return CommandResult(
            True,
            "You have opted out of roasts." if opt_out else "You have opted back in to roasts.",
        )

    async def _cmd_roast_in(self, _cmd: ParsedCommand, ident: Identity) -> CommandResult:
        self.db.set_roast_optout(ident.uid or ident.name, False)
        return CommandResult(True, "You have opted back in to roasts.")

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
