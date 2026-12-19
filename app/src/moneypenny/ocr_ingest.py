"""Async FastAPI upload route, background worker, and two-stage local Vision OCR
runner for Moneypenny (MIT License).

Wires `moneypenny.ingest_schemas` into Moneypenny's OpenAI-compatible local LLM
endpoint (Ollama / llama-server).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import difflib
import hashlib
import io
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, ValidationError

from moneypenny.ingest_schemas import (
    AsopHangarExtraction,
    CommodityTerminalExtraction,
    ContractHaulingExtraction,
    GameEnvironment,
    IngestReviewDecision,
    IngestStatus,
    IngestUploadResponse,
    RefineryOrderExtraction,
    ScreenshotClassification,
    ScreenshotKind,
)

try:
    from PIL import Image, ImageEnhance, ImageOps
except ImportError:  # pragma: no cover - optional preprocessing fallback
    Image = None  # type: ignore[assignment]

logger = logging.getLogger("moneypenny.ocr_ingest")

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024
AUTO_COMMIT_CONFIDENCE_THRESHOLD = 0.85
_MERGE_WINDOW_S = 120
_TABLE_INFO_SQL = {
    "economy_terminal_snapshots": "PRAGMA table_info(economy_terminal_snapshots)",
    "user_ships": "PRAGMA table_info(user_ships)",
}
PRICE_OUTLIER_MAX_DEVIATION = 0.35


# ---------------------------------------------------------------------------
# Prompts (Tight, Schema-Constrained for Local Vision Models)
# ---------------------------------------------------------------------------

CLASSIFY_SYSTEM_PROMPT = (
    "You classify Star Citizen game screenshots into exactly one category: "
    "COMMODITY_TERMINAL (trade/TDD/admin kiosk showing commodity buy/sell prices or stock), "
    "ASOP_HANGAR (ship retrieval terminal listing player ships and locations), "
    "REFINERY_ORDER (refinery kiosk showing active or ready refining jobs), "
    "CONTRACT_HAULING (mobiGlas hauling/delivery contract details), or UNKNOWN. "
    "Return strictly valid JSON matching the provided schema."
)

EXTRACT_PROMPTS: dict[ScreenshotKind, str] = {
    ScreenshotKind.COMMODITY_TERMINAL: (
        "Extract every visible commodity row from this Star Citizen trading terminal. "
        "Read terminal_name, terminal_type, environment (LIVE/PTU if shown), and for each row "
        "commodity, price_buy, price_sell, scu_stock, max_scu, supply_status, demand_status, "
        "and supported box_sizes_scu. Do not invent unseen prices or rows. Return strict JSON."
    ),
    ScreenshotKind.ASOP_HANGAR: (
        "Extract every visible ship row from this Star Citizen ASOP ship retrieval terminal. "
        "Read terminal_location (if visible) and for each row ship_name, location, hull_status "
        "(STORED/DELIVERED/DESTROYED/CLAIMABLE/UNKNOWN), and qty. Return strict JSON."
    ),
    ScreenshotKind.REFINERY_ORDER: (
        "Extract active or completed refining jobs from this Star Citizen refinery terminal. "
        "Read station_name and for each order ore_type, method, yield_scu, fee_auec, "
        "minutes_remaining, and ready_for_pickup. Return strict JSON."
    ),
    ScreenshotKind.CONTRACT_HAULING: (
        "Extract hauling contract details from this Star Citizen mobiGlas screen. "
        "Read title, commodity, qty_scu, origin_terminal, destination_terminal, payout_auec, "
        "max_box_size_scu, and brief notes. Return strict JSON."
    ),
}

EXTRACT_MODEL_MAP: dict[ScreenshotKind, type[BaseModel]] = {
    ScreenshotKind.COMMODITY_TERMINAL: CommodityTerminalExtraction,
    ScreenshotKind.ASOP_HANGAR: AsopHangarExtraction,
    ScreenshotKind.REFINERY_ORDER: RefineryOrderExtraction,
    ScreenshotKind.CONTRACT_HAULING: ContractHaulingExtraction,
}


# ---------------------------------------------------------------------------
# Configuration & Canonical Dictionaries
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class VisionOcrConfig:
    """Subset of Moneypenny's LLM and storage settings used by the OCR worker."""

    llm_base_url: str  # e.g. "http://127.0.0.1:11434/v1" or llama-server URL
    vision_model: str  # llm.vision_model (fallback: llm.primary_model)
    llm_api_key: str | None = None
    uploads_dir: Path = Path("data/ingest_uploads")
    request_timeout_s: float = 90.0
    auto_commit_threshold: float = AUTO_COMMIT_CONFIDENCE_THRESHOLD


@dataclass(slots=True)
class CanonicalDictionaries:
    """Local reference catalogs from economy.py, star-citizen.wiki, and UEX cache."""

    commodities: list[str] = field(default_factory=list)
    terminals: list[str] = field(default_factory=list)
    ships: list[str] = field(default_factory=list)
    refinery_methods: list[str] = field(
        default_factory=lambda: [
            "dinyx",
            "ferron",
            "pyrometric",
            "thermokline",
            "electrostarolysis",
            "kazen",
        ]
    )
    # Optional median price lookup: commodity_lower -> median aUEC/SCU from UEX cache
    uex_median_prices: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Schema ensure (idempotent column adds + new tables)
# ---------------------------------------------------------------------------


def _unix_now() -> int:
    return int(time.time())


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    sql = _TABLE_INFO_SQL.get(table)
    if sql is None:
        return set()
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return set()
    return {str(r[1]) for r in rows}


def ensure_ingest_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add columns/tables the OCR ingest pipeline needs.

    Existing single-shot OCR tables are left in place; only missing columns are added.
    """
    econ_cols = _table_columns(conn, "economy_terminal_snapshots")
    if econ_cols and "batch_id" not in econ_cols:
        conn.execute("ALTER TABLE economy_terminal_snapshots ADD COLUMN batch_id TEXT")
    if econ_cols and "ingest_job_id" not in econ_cols:
        conn.execute("ALTER TABLE economy_terminal_snapshots ADD COLUMN ingest_job_id INTEGER")

    ship_cols = _table_columns(conn, "user_ships")
    if ship_cols and "source" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN source TEXT")
    if ship_cols and "hull_status" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN hull_status TEXT")
    if ship_cols and "last_seen_location" not in ship_cols:
        conn.execute("ALTER TABLE user_ships ADD COLUMN last_seen_location TEXT")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ingest_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT,
            owner_key TEXT NOT NULL,
            source_channel TEXT,
            file_path TEXT NOT NULL,
            screenshot_sha256 TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            detected_kind TEXT,
            environment TEXT,
            classifier_conf REAL,
            flags_json TEXT,
            raw_json TEXT,
            canonical_json TEXT,
            error_message TEXT,
            reviewed_by TEXT,
            reviewed_at TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_status ON ingest_jobs(status);
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_sha ON ingest_jobs(screenshot_sha256);
        CREATE INDEX IF NOT EXISTS idx_ingest_jobs_batch ON ingest_jobs(batch_id);

        CREATE TABLE IF NOT EXISTS logistics_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_type TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            priority TEXT NOT NULL DEFAULT 'NORMAL',
            work_order_id INTEGER,
            ingest_job_id INTEGER,
            commodity TEXT,
            qty_scu REAL,
            origin_terminal TEXT,
            destination_terminal TEXT,
            payout_auec REAL,
            min_cargo_scu INTEGER,
            notes TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE INDEX IF NOT EXISTS idx_logistics_jobs_ingest ON logistics_jobs(ingest_job_id);
        """
    )


# ---------------------------------------------------------------------------
# Image Preprocessing Helpers
# ---------------------------------------------------------------------------


def _encode_image_for_vlm(
    file_path: Path,
    *,
    max_edge_px: int,
    enhance_terminal: bool = False,
) -> tuple[str, str]:
    """Load, optionally resize/enhance, and base64-encode an image for a VLM call."""
    raw_bytes = file_path.read_bytes()
    if Image is None:
        ext = file_path.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext or 'png'}"
        return mime, base64.b64encode(raw_bytes).decode("ascii")

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        if max(img.size) > max_edge_px:
            img.thumbnail((max_edge_px, max_edge_px), Image.Resampling.LANCZOS)
        if enhance_terminal:
            # Mild contrast & sharpness boost improves translucent kiosk digits
            img = ImageEnhance.Contrast(img).enhance(1.18)
            img = ImageEnhance.Sharpness(img).enhance(1.25)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return "image/png", base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# Two-Stage Local Vision Runner
# ---------------------------------------------------------------------------


class VisionOcrRunner:
    """Runs Stage 1 classification and Stage 2 schema-locked extraction against
    an OpenAI-compatible local vision endpoint (Ollama ROCm / llama-server)."""

    def __init__(self, config: VisionOcrConfig, client: httpx.AsyncClient | None = None) -> None:
        self._cfg = config
        self._owns_client = client is None
        headers = {"Content-Type": "application/json"}
        if config.llm_api_key:
            headers["Authorization"] = f"Bearer {config.llm_api_key}"
        self._client = client or httpx.AsyncClient(
            base_url=config.llm_base_url.rstrip("/"),
            headers=headers,
            timeout=config.request_timeout_s,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call_structured_vlm(
        self,
        *,
        image_path: Path,
        system_prompt: str,
        user_prompt: str,
        response_model: type[BaseModel],
        max_edge_px: int,
        enhance_terminal: bool = False,
    ) -> Any:
        mime, b64 = await asyncio.to_thread(
            _encode_image_for_vlm,
            image_path,
            max_edge_px=max_edge_px,
            enhance_terminal=enhance_terminal,
        )
        schema = response_model.model_json_schema()
        payload = {
            "model": self._cfg.vision_model,
            "temperature": 0.0,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__,
                    "strict": True,
                    "schema": schema,
                },
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{b64}"},
                        },
                    ],
                },
            ],
        }
        resp = await self._client.post("/chat/completions", json=payload)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return response_model.model_validate_json(content)

    async def classify(self, image_path: Path) -> ScreenshotClassification:
        """Stage 1: fast classification on a downscaled ~768px image."""
        return await self._call_structured_vlm(
            image_path=image_path,
            system_prompt=CLASSIFY_SYSTEM_PROMPT,
            user_prompt="Classify this Star Citizen screenshot.",
            response_model=ScreenshotClassification,
            max_edge_px=768,
            enhance_terminal=False,
        )

    async def extract(self, image_path: Path, kind: ScreenshotKind) -> BaseModel:
        """Stage 2: category-specific structured extraction at higher resolution."""
        model_cls = EXTRACT_MODEL_MAP.get(kind)
        if model_cls is None:
            raise ValueError(f"No extractor defined for screenshot kind: {kind}")
        return await self._call_structured_vlm(
            image_path=image_path,
            system_prompt=EXTRACT_PROMPTS[kind],
            user_prompt=f"Extract structured {kind} data from this screenshot.",
            response_model=model_cls,
            max_edge_px=1920,
            enhance_terminal=True,
        )


# ---------------------------------------------------------------------------
# Canonicalization & Sanity Validation
# ---------------------------------------------------------------------------


def _snap_name(raw: str, candidates: list[str], cutoff: float = 0.82) -> tuple[str, bool]:
    """Fuzzy-snap an OCR string to a canonical catalog name."""
    if not candidates:
        return raw.strip(), True
    lookup = {c.lower(): c for c in candidates}
    cleaned = raw.strip()
    if cleaned.lower() in lookup:
        return lookup[cleaned.lower()], True
    matches = difflib.get_close_matches(cleaned.lower(), list(lookup.keys()), n=1, cutoff=cutoff)
    if matches:
        return lookup[matches[0]], True
    return cleaned, False


def canonicalize_and_validate(
    extracted: BaseModel,
    dictionaries: CanonicalDictionaries,
) -> tuple[dict[str, Any], list[str]]:
    """Normalize extracted names and flag low-confidence or out-of-bounds values."""
    flags: list[str] = []
    data = extracted.model_dump(mode="json")

    if isinstance(extracted, CommodityTerminalExtraction):
        snapped_term, ok = _snap_name(extracted.terminal_name, dictionaries.terminals, cutoff=0.78)
        data["terminal_name"] = snapped_term
        if not ok:
            flags.append(f"unmatched_terminal:{extracted.terminal_name}")
        if not extracted.prices:
            flags.append("empty_price_rows")

        for idx, row in enumerate(data["prices"]):
            snapped_comm, comm_ok = _snap_name(row["commodity"], dictionaries.commodities)
            row["commodity"] = snapped_comm
            if not comm_ok:
                flags.append(f"row[{idx}]:unmatched_commodity:{row['commodity']}")
            if row["row_confidence"] < 0.80:
                flags.append(f"row[{idx}]:low_confidence:{row['row_confidence']:.2f}")

            median = dictionaries.uex_median_prices.get(snapped_comm.lower())
            if median and median > 0:
                for field_name in ("price_buy", "price_sell"):
                    val = row.get(field_name)
                    if val is not None:
                        deviation = abs(val - median) / median
                        if deviation > PRICE_OUTLIER_MAX_DEVIATION:
                            flags.append(
                                f"row[{idx}]:price_outlier:{snapped_comm}:{field_name}={val}"
                            )

    elif isinstance(extracted, AsopHangarExtraction):
        if not extracted.ships:
            flags.append("empty_ship_rows")
        for idx, row in enumerate(data["ships"]):
            snapped_ship, ship_ok = _snap_name(row["ship_name"], dictionaries.ships, cutoff=0.80)
            row["ship_name"] = snapped_ship
            if not ship_ok:
                flags.append(f"row[{idx}]:unmatched_ship:{row['ship_name']}")
            if row["row_confidence"] < 0.80:
                flags.append(f"row[{idx}]:low_confidence:{row['row_confidence']:.2f}")

    elif isinstance(extracted, RefineryOrderExtraction):
        if not extracted.orders:
            flags.append("empty_refinery_orders")
        for idx, row in enumerate(data["orders"]):
            snapped_ore, ore_ok = _snap_name(row["ore_type"], dictionaries.commodities)
            row["ore_type"] = snapped_ore
            if not ore_ok:
                flags.append(f"row[{idx}]:unmatched_ore:{row['ore_type']}")
            if row.get("method"):
                snapped_m, m_ok = _snap_name(row["method"], dictionaries.refinery_methods)
                row["method"] = snapped_m
                if not m_ok:
                    flags.append(f"row[{idx}]:unmatched_method:{row['method']}")

    elif isinstance(extracted, ContractHaulingExtraction):
        if extracted.commodity:
            snapped_comm, ok = _snap_name(extracted.commodity, dictionaries.commodities)
            data["commodity"] = snapped_comm
            if not ok:
                flags.append(f"unmatched_commodity:{extracted.commodity}")
        if not extracted.origin_terminal and not extracted.destination_terminal:
            flags.append("missing_route_terminals")

    return data, flags


# ---------------------------------------------------------------------------
# SQLite Commit Helpers (Target Tables in moneypenny.db)
# ---------------------------------------------------------------------------


def commit_canonical_payload(
    conn: sqlite3.Connection,
    *,
    ingest_job_id: int,
    owner_key: str,
    kind: ScreenshotKind,
    payload: dict[str, Any],
    screenshot_sha256: str,
    batch_id: str | None,
    verified_status: str,
) -> dict[str, Any]:
    """Write a validated or human-approved OCR payload to the target domain table(s)."""
    if kind == ScreenshotKind.COMMODITY_TERMINAL:
        # Merge into an existing snapshot if part of the same batch & terminal within 2 min
        now = _unix_now()
        existing = conn.execute(
            """
            SELECT id, prices_json
            FROM economy_terminal_snapshots
            WHERE created_by = ?
              AND terminal_name = ?
              AND (
                    (batch_id IS NOT NULL AND batch_id = ?)
                    OR received_at >= ?
                  )
            ORDER BY id DESC
            LIMIT 1
            """,
            (owner_key, payload["terminal_name"], batch_id, now - _MERGE_WINDOW_S),
        ).fetchone()

        if existing:
            merged_by_comm = {
                row["commodity"].lower(): row for row in json.loads(existing["prices_json"])
            }
            for row in payload.get("prices", []):
                merged_by_comm[row["commodity"].lower()] = row
            conn.execute(
                """
                UPDATE economy_terminal_snapshots
                SET prices_json = ?, status = ?, ingest_job_id = ?
                WHERE id = ?
                """,
                (
                    json.dumps(list(merged_by_comm.values())),
                    verified_status,
                    ingest_job_id,
                    existing["id"],
                ),
            )
            return {"table": "economy_terminal_snapshots", "merged_id": existing["id"]}

        cur = conn.execute(
            """
            INSERT INTO economy_terminal_snapshots (
                source, game_version, environment, id_terminal, terminal_name, type,
                prices_json, screenshot_sha256, captured_at, received_at, status,
                created_by, ingest_job_id, batch_id
            )
            VALUES (
                'terminal_ocr', ?, ?, 0, ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?, ?
            )
            """,
            (
                payload.get("game_version") or "unknown",
                payload.get("environment") or GameEnvironment.UNKNOWN,
                payload["terminal_name"],
                payload.get("terminal_type") or "commodity",
                json.dumps(payload.get("prices", [])),
                screenshot_sha256,
                now,
                now,
                verified_status,
                owner_key,
                ingest_job_id,
                batch_id,
            ),
        )
        return {"table": "economy_terminal_snapshots", "inserted_id": cur.lastrowid}

    if kind == ScreenshotKind.ASOP_HANGAR:
        # Ensure hangar_profiles row exists for owner_key
        now = _unix_now()
        conn.execute(
            """
            INSERT OR IGNORE INTO hangar_profiles (owner_key, updated_at)
            VALUES (?, ?)
            """,
            (owner_key, now),
        )
        upserted = 0
        for ship in payload.get("ships", []):
            ship_id = ship["ship_name"].lower().replace(" ", "_")
            conn.execute(
                """
                INSERT INTO user_ships (
                    owner_key, ship_id, ship_name, qty, notes, catalog_matched,
                    updated_at, source, hull_status, last_seen_location
                )
                VALUES (
                    ?, ?, ?, ?, '', 1,
                    ?,
                    'ocr_asop', ?, ?
                )
                ON CONFLICT(owner_key, ship_id) DO UPDATE SET
                    ship_name = excluded.ship_name,
                    qty = MAX(user_ships.qty, excluded.qty),
                    source = 'ocr_asop',
                    hull_status = excluded.hull_status,
                    last_seen_location = COALESCE(excluded.last_seen_location, user_ships.last_seen_location),
                    updated_at = excluded.updated_at
                """,
                (
                    owner_key,
                    ship_id,
                    ship["ship_name"],
                    ship.get("qty", 1),
                    now,
                    ship.get("hull_status", "UNKNOWN"),
                    ship.get("location") or payload.get("terminal_location"),
                ),
            )
            upserted += 1
        return {"table": "user_ships", "upserted_count": upserted}

    if kind == ScreenshotKind.REFINERY_ORDER:
        created_jobs: list[int] = []
        station = payload["station_name"]
        for order in payload.get("orders", []):
            wo_cur = conn.execute(
                """
                INSERT INTO work_orders (item_name, qty, lines_json, created_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    f"Refined {order['ore_type']} ({station})",
                    int(round(order.get("yield_scu") or 0)),
                    json.dumps(order),
                    owner_key,
                    _unix_now(),
                ),
            )
            if order.get("ready_for_pickup"):
                lj_cur = conn.execute(
                    """
                    INSERT INTO logistics_jobs (
                        job_type, title, status, priority, work_order_id, ingest_job_id,
                        commodity, qty_scu, origin_terminal, min_cargo_scu, created_by
                    )
                    VALUES ('REFINERY_PICKUP', ?, 'OPEN', 'NORMAL', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"Refinery Pickup: {order['yield_scu']:.0f} SCU {order['ore_type']} @ {station}",
                        wo_cur.lastrowid,
                        ingest_job_id,
                        order["ore_type"],
                        order["yield_scu"],
                        station,
                        int(round(order["yield_scu"])),
                        owner_key,
                    ),
                )
                if lj_cur.lastrowid is not None:
                    created_jobs.append(lj_cur.lastrowid)
        return {"table": "work_orders", "created_logistics_jobs": created_jobs}

    if kind == ScreenshotKind.CONTRACT_HAULING:
        qty = payload.get("qty_scu")
        cur = conn.execute(
            """
            INSERT INTO logistics_jobs (
                job_type, title, status, priority, ingest_job_id, commodity, qty_scu,
                origin_terminal, destination_terminal, payout_auec, min_cargo_scu,
                notes, created_by
            )
            VALUES ('COMMODITY_HAUL', ?, 'OPEN', 'NORMAL', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["title"],
                ingest_job_id,
                payload.get("commodity"),
                qty,
                payload.get("origin_terminal"),
                payload.get("destination_terminal"),
                payload.get("payout_auec"),
                int(round(qty)) if qty is not None else None,
                payload.get("notes"),
                owner_key,
            ),
        )
        return {"table": "logistics_jobs", "inserted_id": cur.lastrowid}

    raise ValueError(f"Unsupported commit kind: {kind}")


# ---------------------------------------------------------------------------
# Async Background Worker
# ---------------------------------------------------------------------------


class OcrIngestWorker:
    """Drains `ingest_jobs` asynchronously so local VLM inference never blocks
    FastAPI routes or TeamSpeak commands."""

    def __init__(
        self,
        *,
        db_path: Path,
        runner: VisionOcrRunner,
        dictionaries_provider: Callable[[], CanonicalDictionaries],
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._db_path = db_path
        self._runner = runner
        self._dictionaries_provider = dictionaries_provider
        self._on_event = on_event
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        ensure_ingest_schema(conn)
        return conn

    async def start(self) -> None:
        """Recover any unfinished PENDING jobs from SQLite and start the worker loop."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM ingest_jobs WHERE status = 'PENDING' ORDER BY id ASC"
            ).fetchall()
        for row in rows:
            await self._queue.put(int(row["id"]))
        self._task = asyncio.create_task(self._run_loop(), name="moneypenny-ocr-ingest")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._runner.aclose()

    async def enqueue_file(
        self,
        *,
        owner_key: str,
        source_channel: str,
        file_bytes: bytes,
        filename: str,
        uploads_dir: Path,
        batch_id: str | None = None,
    ) -> IngestUploadResponse:
        """Persist upload, deduplicate by SHA-256, and enqueue for background OCR."""
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError(f"Unsupported screenshot extension: {ext}")

        sha256 = hashlib.sha256(file_bytes).hexdigest()
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dest_path = uploads_dir / f"{sha256}{ext}"

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, batch_id, status FROM ingest_jobs WHERE screenshot_sha256 = ? AND owner_key = ?",
                (sha256, owner_key),
            ).fetchone()
            if existing:
                return IngestUploadResponse(
                    ingest_job_id=int(existing["id"]),
                    batch_id=existing["batch_id"],
                    screenshot_sha256=sha256,
                    status=IngestStatus(existing["status"]),
                    deduplicated=True,
                )

            dest_path.write_bytes(file_bytes)
            cur = conn.execute(
                """
                INSERT INTO ingest_jobs (
                    batch_id, owner_key, source_channel, file_path, screenshot_sha256, status
                )
                VALUES (?, ?, ?, ?, ?, 'PENDING')
                """,
                (batch_id, owner_key, source_channel, str(dest_path), sha256),
            )
            job_id = int(cur.lastrowid or 0)

        await self._queue.put(job_id)
        return IngestUploadResponse(
            ingest_job_id=job_id,
            batch_id=batch_id,
            screenshot_sha256=sha256,
            status=IngestStatus.PENDING,
            deduplicated=False,
        )

    async def _run_loop(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                await self._process_job(job_id)
            except Exception:
                logger.exception("Unhandled error processing ingest_job_id=%s", job_id)
            finally:
                self._queue.task_done()

    async def _process_job(self, job_id: int) -> None:
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM ingest_jobs WHERE id = ?", (job_id,)).fetchone()
            if not job or job["status"] != IngestStatus.PENDING:
                return
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'PROCESSING', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (job_id,),
            )

        image_path = Path(job["file_path"])
        try:
            # Stage 1: Fast Classification
            cls = await self._runner.classify(image_path)
            if cls.kind == ScreenshotKind.UNKNOWN:
                self._mark_job(
                    job_id,
                    status=IngestStatus.NEEDS_REVIEW,
                    kind=cls.kind,
                    env=cls.environment,
                    conf=cls.confidence,
                    flags=["unknown_screenshot_kind"],
                    raw_json=cls.model_dump_json(),
                )
                await self._emit("ingest_needs_review", {"ingest_job_id": job_id, "kind": cls.kind})
                return

            # Stage 2: Per-Category Extraction
            extracted = await self._runner.extract(image_path, cls.kind)
            dictionaries = self._dictionaries_provider()
            canonical, flags = canonicalize_and_validate(extracted, dictionaries)

            should_auto_commit = (
                cls.confidence >= self._runner._cfg.auto_commit_threshold and not flags
            )
            if should_auto_commit:
                with self._connect() as conn:
                    commit_info = commit_canonical_payload(
                        conn,
                        ingest_job_id=job_id,
                        owner_key=job["owner_key"],
                        kind=cls.kind,
                        payload=canonical,
                        screenshot_sha256=job["screenshot_sha256"],
                        batch_id=job["batch_id"],
                        verified_status="auto_committed",
                    )
                    conn.execute(
                        """
                        UPDATE ingest_jobs
                        SET detected_kind = ?, environment = ?, classifier_conf = ?,
                            status = 'AUTO_COMMITTED', flags_json = '[]',
                            raw_json = ?, canonical_json = ?,
                            updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        WHERE id = ?
                        """,
                        (
                            cls.kind,
                            cls.environment,
                            cls.confidence,
                            extracted.model_dump_json(),
                            json.dumps(canonical),
                            job_id,
                        ),
                    )
                await self._emit(
                    "ingest_committed",
                    {"ingest_job_id": job_id, "kind": cls.kind, **commit_info},
                )
            else:
                self._mark_job(
                    job_id,
                    status=IngestStatus.NEEDS_REVIEW,
                    kind=cls.kind,
                    env=cls.environment,
                    conf=cls.confidence,
                    flags=flags or [f"low_classifier_conf:{cls.confidence:.2f}"],
                    raw_json=extracted.model_dump_json(),
                    canonical_json=json.dumps(canonical),
                )
                await self._emit(
                    "ingest_needs_review",
                    {"ingest_job_id": job_id, "kind": cls.kind, "flags": flags},
                )

        except (httpx.HTTPError, ValidationError, ValueError) as exc:
            self._mark_job(
                job_id,
                status=IngestStatus.FAILED,
                error_message=str(exc)[:500],
            )
            await self._emit("ingest_failed", {"ingest_job_id": job_id, "error": str(exc)})

    def _mark_job(
        self,
        job_id: int,
        *,
        status: IngestStatus,
        kind: ScreenshotKind | None = None,
        env: GameEnvironment | None = None,
        conf: float | None = None,
        flags: list[str] | None = None,
        raw_json: str | None = None,
        canonical_json: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = ?,
                    detected_kind = COALESCE(?, detected_kind),
                    environment = COALESCE(?, environment),
                    classifier_conf = COALESCE(?, classifier_conf),
                    flags_json = COALESCE(?, flags_json),
                    raw_json = COALESCE(?, raw_json),
                    canonical_json = COALESCE(?, canonical_json),
                    error_message = COALESCE(?, error_message),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (
                    status,
                    kind,
                    env,
                    conf,
                    json.dumps(flags) if flags is not None else None,
                    raw_json,
                    canonical_json,
                    error_message,
                    job_id,
                ),
            )

    async def _emit(self, event_name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            await self._on_event(event_name, payload)


# ---------------------------------------------------------------------------
# FastAPI Router Factory (Mount inside moneypenny-app)
# ---------------------------------------------------------------------------


def create_ingest_router(
    *,
    worker: OcrIngestWorker,
    uploads_dir: Path,
    get_current_owner_key: Callable[..., str],
    require_analyst_owner_key: Callable[..., str],
) -> APIRouter:
    """Build the `/api/v1/ingest` FastAPI router using Moneypenny's auth deps."""
    router = APIRouter(prefix="/api/v1/ingest", tags=["ocr-ingest"])

    @router.post(
        "/screenshot",
        response_model=list[IngestUploadResponse],
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def upload_screenshots(
        files: list[UploadFile] = File(...),
        batch_id: str | None = Form(default=None),
        source_channel: str = Form(default="operator_console"),
        owner_key: str = Depends(get_current_owner_key),
    ) -> list[IngestUploadResponse]:
        resolved_batch = batch_id or (uuid.uuid4().hex if len(files) > 1 else None)
        responses: list[IngestUploadResponse] = []
        for upload in files:
            content = await upload.read()
            if len(content) > MAX_SCREENSHOT_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Screenshot exceeds 16 MB.",
                )
            try:
                res = await worker.enqueue_file(
                    owner_key=owner_key,
                    source_channel=source_channel,
                    file_bytes=content,
                    filename=upload.filename or "upload.png",
                    uploads_dir=uploads_dir,
                    batch_id=resolved_batch,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            responses.append(res)
        return responses

    @router.post("/review/{ingest_job_id}")
    async def review_ingest_job(
        ingest_job_id: int,
        decision: IngestReviewDecision,
        reviewer_key: str = Depends(require_analyst_owner_key),
    ) -> dict[str, Any]:
        with worker._connect() as conn:
            job = conn.execute(
                "SELECT * FROM ingest_jobs WHERE id = ?", (ingest_job_id,)
            ).fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="Ingest job not found.")

            if str(job["status"]) != IngestStatus.NEEDS_REVIEW.value:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Ingest job is not awaiting review.",
                )

            if decision.action == "reject":
                conn.execute(
                    """
                    UPDATE ingest_jobs
                    SET status = 'REJECTED', reviewed_by = ?,
                        reviewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ?
                    """,
                    (reviewer_key, ingest_job_id),
                )
                return {"ingest_job_id": ingest_job_id, "status": IngestStatus.REJECTED}

            try:
                kind = decision.corrected_kind or ScreenshotKind(str(job["detected_kind"] or ""))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Unknown screenshot kind.") from exc
            model_cls = EXTRACT_MODEL_MAP.get(kind)
            if model_cls is None:
                raise HTTPException(
                    status_code=400,
                    detail="This screenshot kind cannot be committed.",
                )
            if decision.corrected_payload is not None:
                raw_payload = decision.corrected_payload
            else:
                try:
                    raw_payload = json.loads(job["canonical_json"] or "{}")
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="Stored payload is not valid JSON.",
                    ) from exc
            try:
                payload = model_cls.model_validate(raw_payload).model_dump(mode="json")
            except ValidationError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Payload does not match the screenshot kind.",
                ) from exc
            commit_info = commit_canonical_payload(
                conn,
                ingest_job_id=ingest_job_id,
                owner_key=job["owner_key"],
                kind=kind,
                payload=payload,
                screenshot_sha256=job["screenshot_sha256"],
                batch_id=job["batch_id"],
                verified_status="verified",
            )
            conn.execute(
                """
                UPDATE ingest_jobs
                SET detected_kind = ?, canonical_json = ?, status = 'VERIFIED',
                    reviewed_by = ?, reviewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (kind, json.dumps(payload), reviewer_key, ingest_job_id),
            )
        await worker._emit("ingest_verified", {"ingest_job_id": ingest_job_id, **commit_info})
        return {"ingest_job_id": ingest_job_id, "status": IngestStatus.VERIFIED, **commit_info}

    return router
