"""Live Operations Scribe & AAR Generator (`E1`), TeamSpeak Channel HUD (`E3`),
and Auto-Follow / Idle-Channel presence autopilot.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from moneypenny.brain import LlmClient
from moneypenny.config import AppSettings
from moneypenny.db.store import Database
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.rag import DoctrineStore, export_markdown_document, safe_doctrine_name

log = logging.getLogger(__name__)


@dataclass(slots=True)
class OpEntry:
    timestamp_iso: str
    speaker: str
    kind: str  # "voice" | "note"
    text: str


@dataclass
class ActiveOperation:
    name: str
    commander: str
    started_at: float = field(default_factory=time.time)
    started_iso: str = field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
    )
    entries: list[OpEntry] = field(default_factory=list)


class OpsScribe:
    """Rolling per-speaker operation transcript recorder & Typst PDF AAR synthesizer (`E1`)."""

    def __init__(self, max_entries: int = 2000) -> None:
        self.max_entries = max_entries
        self.active: ActiveOperation | None = None

    @property
    def is_recording(self) -> bool:
        return self.active is not None

    def status_summary(self) -> dict[str, Any]:
        if self.active is None:
            return {"active": False, "name": None, "entries": 0}
        elapsed_min = round((time.time() - self.active.started_at) / 60.0, 1)
        return {
            "active": True,
            "name": self.active.name,
            "commander": self.active.commander,
            "started_iso": self.active.started_iso,
            "elapsed_min": elapsed_min,
            "entries": len(self.active.entries),
        }

    def start(self, name: str, commander: str) -> ActiveOperation:
        clean_name = name.strip().strip("\"'") or "Unnamed Operation"
        self.active = ActiveOperation(name=clean_name, commander=commander)
        return self.active

    def record_voice(self, callsign: str, text: str) -> None:
        if self.active is None or not text.strip():
            return
        if len(self.active.entries) >= self.max_entries:
            self.active.entries.pop(0)
        ts = datetime.datetime.now(datetime.UTC).strftime("%H:%M:%S")
        self.active.entries.append(OpEntry(timestamp_iso=ts, speaker=callsign, kind="voice", text=text.strip()))

    def add_note(self, author: str, note: str) -> bool:
        if self.active is None or not note.strip():
            return False
        ts = datetime.datetime.now(datetime.UTC).strftime("%H:%M:%S")
        self.active.entries.append(OpEntry(timestamp_iso=ts, speaker=author, kind="note", text=note.strip()))
        return True

    async def finish_and_export(
        self,
        *,
        llm: LlmClient,
        doctrine: DoctrineStore,
        exports_dir: Path,
    ) -> dict[str, Any]:
        if self.active is None:
            raise RuntimeError("No active operation is currently recording.")
        op = self.active
        self.active = None

        ended_iso = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
        date_prefix = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
        slug = re.sub(r"[^a-z0-9]+", "-", op.name.lower()).strip("-")[:48] or "op"
        duration_min = max(1, round((time.time() - op.started_at) / 60.0))

        transcript_lines = [
            f"[{e.timestamp_iso}] ({e.kind.upper()}) {e.speaker}: {e.text}" for e in op.entries[-400:]
        ]
        transcript_block = "\n".join(transcript_lines) if transcript_lines else "(No comms recorded during window.)"

        body_md = ""
        if llm.settings.enabled and op.entries:
            prompt = (
                f"Synthesize a structured military After-Action Report (AAR) for Operation '{op.name}' "
                f"(Commander: {op.commander}, Duration: {duration_min} min) from the live TeamSpeak log below.\n"
                "Include sections: ## Executive Summary, ## Timeline of Key Events, "
                "## Tactical Decisions & Comms, ## Friction & Losses, and ## Action Items.\n\n"
                f"Comms Log:\n{transcript_block}"
            )
            synthesized = await llm.chat(prompt, session_key=f"aar:{slug}", analyst=True, fresh=True)
            if synthesized and not synthesized.startswith("Unable to reach LLM"):
                body_md = synthesized

        if not body_md:
            notes_only = [f"- **{e.timestamp_iso}** ({e.speaker}): {e.text}" for e in op.entries[:50]]
            body_md = (
                "## Executive Summary\n"
                f"Operation **{op.name}** commanded by **{op.commander}** ran from {op.started_iso} to {ended_iso} "
                f"({duration_min} min, {len(op.entries)} logged comms/events).\n\n"
                "## Recorded Timeline\n"
                + ("\n".join(notes_only) if notes_only else "- No voice or manual markers captured.")
            )

        full_doc = (
            "---\n"
            f'title: "AAR: {op.name} ({date_prefix})"\n'
            "classification: org\n"
            "tags: [aar, ops, intsum]\n"
            "---\n\n"
            f"# After-Action Report — {op.name}\n\n"
            f"- **Commander:** {op.commander}\n"
            f"- **Window:** {op.started_iso} → {ended_iso} ({duration_min} min)\n"
            f"- **Logged Entries:** {len(op.entries)}\n\n"
            f"{body_md}\n"
        )

        rel_doc = safe_doctrine_name(f"aars/{date_prefix}-{slug}.md") or f"aars/{date_prefix}-op.md"
        ingested = await doctrine.write_and_ingest(rel_doc, full_doc)

        pdf_name: str | None = None
        try:
            pdf_path = await export_markdown_document(
                full_doc,
                stem=f"aar-{date_prefix}-{slug}",
                fmt="pdf",
                exports_dir=exports_dir,
            )
            pdf_name = pdf_path.name
        except Exception as exc:
            log.debug("Typst/Pandoc PDF export skipped (Markdown AAR saved): %s", exc)
            out_dir = Path(exports_dir).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            md_fallback = out_dir / f"aar-{date_prefix}-{slug}.md"
            md_fallback.write_text(full_doc, encoding="utf-8")

        return {
            "name": op.name,
            "entries": len(op.entries),
            "doctrine_source": ingested["source"],
            "chunks": ingested["chunks"],
            "pdf": pdf_name,
        }


class TsHudSynchronizer:
    """Rate-limited Live TeamSpeak Channel & Client HUD Synchronizer (`E3`)."""

    def __init__(self, ipc: MediaIpcClient, db: Database) -> None:
        self.ipc = ipc
        self.db = db
        self._last_push_ts: float = 0.0
        self._last_signature: str = ""
        self._pending_task: asyncio.Task[None] | None = None

    def format_hud(
        self,
        *,
        settings: AppSettings,
        player_snap: dict[str, Any],
        radio_status: dict[str, Any],
        op_status: dict[str, Any],
    ) -> tuple[str, str, str]:
        cur = player_snap.get("current")
        if cur:
            state = "Paused" if player_snap.get("paused") else "Now"
            artist = f" - {cur['artist']}" if cur.get("artist") else ""
            np_part = f"{state}: {cur['title']}{artist}"
        else:
            np_part = "Deck: Idle"

        q_len = int(player_snap.get("queue_len", 0))
        radio_part = f"Radio: {radio_status.get('station_name', 'ON')}" if radio_status.get("enabled") else "Radio: off"
        orders = self.db.list_work_orders(limit=5)
        wo_part = f"WOs: {len(orders)}"
        op_part = f" | OP: {op_status['name']}" if op_status.get("active") else ""

        client_desc = f"{np_part} | Q:{q_len} | {radio_part} | {wo_part}{op_part}"[:200]
        topic = f"{np_part} [{radio_part}]"[:80]

        wo_lines = [f"• #{o['id']}: {o['qty']}x {o['item_name']}" for o in orders] or ["• None open"]
        op_line = (
            f"[b]Active Op:[/b] {op_status['name']} ({op_status['entries']} comms)\n"
            if op_status.get("active")
            else ""
        )
        chan_desc = (
            f"[b]{settings.bot_nickname} Live Ops HUD[/b]\n"
            f"[b]Audio:[/b] {np_part} (Queue: {q_len}, Vol: {int(player_snap.get('volume', 50))}%)\n"
            f"[b]Radio:[/b] {radio_part}\n"
            + op_line
            + "[b]Open Work Orders:[/b]\n"
            + "\n".join(wo_lines)
        )
        return client_desc, topic, chan_desc

    async def sync_now(
        self,
        *,
        settings: AppSettings,
        player_snap: dict[str, Any],
        radio_status: dict[str, Any],
        op_status: dict[str, Any],
        force: bool = False,
    ) -> bool:
        hud_cfg = settings.hud
        if not hud_cfg.enabled or not self.ipc.connected or not self.ipc.ts_connected:
            return False

        client_desc, topic, chan_desc = self.format_hud(
            settings=settings,
            player_snap=player_snap,
            radio_status=radio_status,
            op_status=op_status,
        )
        sig = f"{client_desc}|{hud_cfg.hud_channel_id}|{chan_desc}"
        if not force and sig == self._last_signature:
            return False

        now = time.monotonic()
        elapsed = now - self._last_push_ts
        if not force and elapsed < hud_cfg.min_interval_sec:
            if self._pending_task is None or self._pending_task.done():
                delay = max(0.2, hud_cfg.min_interval_sec - elapsed)
                self._pending_task = asyncio.create_task(
                    self._delayed_push(delay, settings, player_snap, radio_status, op_status)
                )
            return False

        self._last_push_ts = now
        self._last_signature = sig
        cid = hud_cfg.hud_channel_id if hud_cfg.hud_channel_id > 0 else None
        return await self.ipc.set_hud(
            client_description=client_desc if hud_cfg.update_client_description else None,
            channel_id=cid,
            channel_topic=topic if cid else None,
            channel_description=chan_desc if cid else None,
        )

    async def _delayed_push(
        self,
        delay: float,
        settings: AppSettings,
        player_snap: dict[str, Any],
        radio_status: dict[str, Any],
        op_status: dict[str, Any],
    ) -> None:
        await asyncio.sleep(delay)
        await self.sync_now(
            settings=settings,
            player_snap=player_snap,
            radio_status=radio_status,
            op_status=op_status,
            force=True,
        )


_AFK_CHANNEL_RE = re.compile(r"(?:afk|\baway\b)", re.IGNORECASE)


def is_afk_channel_name(name: str) -> bool:
    """Return True for AFK / Away channels (e.g. 'AFK', 'Away', 'AFK / Away')."""
    return bool(_AFK_CHANNEL_RE.search(name or ""))


def pick_autofollow_target(
    clients: list[dict[str, Any]],
    channels: list[dict[str, Any]],
    *,
    self_client_id: int,
    current_channel_id: int,
    auto_follow: bool,
    idle_channel: str,
) -> tuple[int | None, str | None]:
    """Compute `(target_channel_id, target_channel_name)` for `auto_follow` / `idle_channel`."""
    afk_cids = {
        int(ch.get("id", 0))
        for ch in channels
        if is_afk_channel_name(str(ch.get("name") or ""))
    }
    own_cid = current_channel_id
    if self_client_id > 0:
        for c in clients:
            if int(c.get("id", 0)) == self_client_id and int(c.get("channel_id", 0)) > 0:
                own_cid = int(c["channel_id"])
                break

    counts: dict[int, int] = {}
    for c in clients:
        if int(c.get("client_type", 0)) == 1:
            continue
        cid = int(c.get("channel_id", 0))
        clid = int(c.get("id", 0))
        if cid <= 0 or (self_client_id > 0 and clid == self_client_id):
            continue
        counts[cid] = counts.get(cid, 0) + 1

    # Occupants of an AFK/Away channel never trap Moneypenny away from active channels.
    own_humans = 0 if own_cid in afk_cids else (counts.get(own_cid, 0) if own_cid > 0 else 0)
    if own_humans > 0:
        return None, None

    if auto_follow:
        eligible = [(cnt, cid) for cid, cnt in counts.items() if cnt > 0 and cid not in afk_cids and cid != own_cid]
        if eligible:
            # Highest human count first, lowest channel_id tie-breaker
            eligible.sort(key=lambda pair: (-pair[0], pair[1]))
            return eligible[0][1], None

    non_afk_counts = {cid: cnt for cid, cnt in counts.items() if cid not in afk_cids}
    idle = idle_channel.strip()
    if idle and not non_afk_counts:
        if idle.isdigit():
            idle_cid = int(idle)
            if idle_cid != own_cid:
                return idle_cid, None
        else:
            for ch in channels:
                if str(ch.get("name") or "").strip().lower() == idle.lower():
                    if int(ch.get("id", 0)) != own_cid:
                        return int(ch["id"]), None
                    return None, None
            return None, idle

    return None, None
