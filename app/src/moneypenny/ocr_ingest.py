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
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, ValidationError

from moneypenny.db.store import ensure_ingest_schema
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
except ImportError:  # pragma: no cover - pillow is a declared dependency
    Image = None  # type: ignore[assignment]

logger = logging.getLogger("moneypenny.ocr_ingest")

__all__ = [
    "ALLOWED_EXTENSIONS",
    "AUTO_COMMIT_CONFIDENCE_THRESHOLD",
    "CanonicalDictionaries",
    "DEFAULT_SC_COMMODITIES",
    "DEFAULT_SC_TERMINALS",
    "EXTRACT_MODEL_MAP",
    "EXTRACT_PROMPTS",
    "MAX_BATCH_BYTES",
    "MAX_BATCH_FILES",
    "MAX_SCREENSHOT_BYTES",
    "OcrIngestWorker",
    "PRICE_OUTLIER_MAX_DEVIATION",
    "VisionOcrConfig",
    "VisionOcrRunner",
    "apply_ingest_review",
    "canonicalize_and_validate",
    "commit_canonical_payload",
    "create_ingest_router",
    "ensure_ingest_schema",
]

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_BATCH_FILES = 20
AUTO_COMMIT_CONFIDENCE_THRESHOLD = 0.85
_MERGE_WINDOW_S = 120
_BATCH_MERGE_WINDOW_S = 3600
PRICE_OUTLIER_MAX_DEVIATION = 0.35

DEFAULT_SC_COMMODITIES: tuple[str, ...] = (
    "Medical Supplies",
    "Stims",
    "Processed Food",
    "Distilled Spirits",
    "Agricultural Supplies",
    "Scrap",
    "Compboard",
    "CMAT",
    "RMC",
    "Altruciatoxin",
    "WiDoW",
    "Maze",
    "SLAM",
    "Neon",
    "E'tam",
    "Astatine",
    "Chlorine",
    "Fluorine",
    "Hydrogen",
    "Iodine",
    "Helium",
)

DEFAULT_SC_TERMINALS: tuple[str, ...] = (
    "Area18 TDD",
    "Orison TDD",
    "New Babbage TDD",
    "Lorville CBD",
    "Lorville L19 Admin",
    "Seraphim Station",
    "Everus Harbor",
    "Baijini Point",
    "Port Tressler",
    "Grim HEX",
    "CRU-L1",
    "HUR-L1",
    "HUR-L2",
    "ARC-L1",
    "MIC-L1",
    "Magnus Gateway",
    "Pyro Gateway",
    "Terra Gateway",
    "Ruin Station",
    "Checkmate",
    "Orbituary",
    "Brio's Breaker Yard",
    "Devlin Scrap & Salvage",
    "Samson & Son's Salvage Center",
)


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
    stage2_model: str = ""  # operator vision_vlm_model; empty falls back to vision_model
    triage_enabled: bool = True
    llm_api_key: str | None = None
    uploads_dir: Path = Path("data/ingest_uploads")
    request_timeout_s: float = 90.0
    auto_commit_threshold: float = AUTO_COMMIT_CONFIDENCE_THRESHOLD
    enabled: bool = True


@dataclass(slots=True)
class CanonicalDictionaries:
    """Local reference catalogs from economy.py, star-citizen.wiki, and UEX cache."""

    commodities: list[str] = field(default_factory=list)
    terminals: list[str] = field(default_factory=list)
    ships: list[str] = field(default_factory=list)
    refinery_methods: list[str] = field(
        default_factory=lambda: [
            "Dinyx Solventation",
            "Ferron Exchange",
            "Pyrometric Chromalysis",
            "Cormack Method",
            "Thermonatic Deposition",
            "XCR Reaction",
            "Electrostarolysis",
            "Kazen Winnowing",
            "Gaskin Process",
        ]
    )
    # Optional median price lookup: commodity_lower -> median aUEC/SCU from UEX cache
    uex_median_prices: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Small Helpers
# ---------------------------------------------------------------------------


def _unix_now() -> int:
    return int(time.time())


def _normalize_base_v1(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/v1") else f"{cleaned}/v1"


def _has_valid_image_magic(raw_bytes: bytes) -> bool:
    if len(raw_bytes) < 12:
        return False
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return True
    return raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"


def _make_strict_schema(node: Any) -> Any:
    """Recursively add ``additionalProperties: false`` to JSON object schemas."""
    if isinstance(node, list):
        return [_make_strict_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {k: _make_strict_schema(v) for k, v in node.items()}
    if out.get("type") == "object" and "properties" in out and "additionalProperties" not in out:
        out["additionalProperties"] = False
    return out


def _extract_json_text(raw: str) -> str:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


def _atomic_write_if_missing(dest_path: Path, data: bytes) -> None:
    """Write ``data`` to ``dest_path`` atomically without clobbering an existing file."""
    if dest_path.exists():
        return
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(dest_path.parent), prefix=".ingest-", suffix=".tmp")
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if not dest_path.exists():
            os.replace(tmp_path, dest_path)
            tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


# ---------------------------------------------------------------------------
# Image Preprocessing Helpers
# ---------------------------------------------------------------------------


def _encode_image_for_vlm(
    file_path: Path,
    *,
    max_edge_px: int,
    enhance_terminal: bool = False,
) -> tuple[str, str]:
    """Load, validate header, optionally resize/enhance, and base64-encode an image."""
    raw_bytes = file_path.read_bytes()
    if not raw_bytes or not _has_valid_image_magic(raw_bytes):
        raise ValueError("Invalid or unsupported image file header.")
    if Image is None:
        ext = file_path.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext or 'png'}"
        return mime, base64.b64encode(raw_bytes).decode("ascii")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            if width <= 0 or height <= 0 or (width * height) > 36_000_000 or max(width, height) > 10_000:
                raise ValueError("Screenshot dimensions are not allowed.")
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
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Corrupt or unreadable screenshot image: {exc}") from exc


# ---------------------------------------------------------------------------
# Two-Stage Local Vision Runner
# ---------------------------------------------------------------------------


class VisionOcrRunner:
    """Runs Stage 1 classification and Stage 2 schema-locked extraction against
    an OpenAI-compatible local vision endpoint (Ollama ROCm / llama-server)."""

    def __init__(self, config: VisionOcrConfig, client: httpx.AsyncClient | None = None) -> None:
        self._cfg = config
        self._owns_client = client is None
        # One client for the runner lifetime, with no frozen base URL or auth.
        # update_config only swaps settings so an in-flight call keeps its client.
        self._client = client or httpx.AsyncClient()

    def _request_headers(self, config: VisionOcrConfig) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if config.llm_api_key:
            headers["Authorization"] = f"Bearer {config.llm_api_key}"
        return headers

    def update_config(self, config: VisionOcrConfig) -> None:
        """Hot-reload vision endpoint, model, API key, timeout, and enabled state."""
        self._cfg = config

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
        model: str | None = None,
    ) -> Any:
        cfg = self._cfg
        base = _normalize_base_v1(cfg.llm_base_url)
        if not cfg.enabled:
            raise RuntimeError("Vision LLM is disabled in settings.")
        chosen = (model if model is not None else cfg.vision_model).strip()
        if not base or not chosen:
            raise RuntimeError("Vision LLM endpoint or model is not configured.")

        mime, b64 = await asyncio.to_thread(
            _encode_image_for_vlm,
            image_path,
            max_edge_px=max_edge_px,
            enhance_terminal=enhance_terminal,
        )
        schema = _make_strict_schema(response_model.model_json_schema())
        payload: dict[str, Any] = {
            "model": chosen,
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
        url = f"{base}/chat/completions"
        headers = self._request_headers(cfg)
        resp = await self._client.post(
            url, json=payload, headers=headers, timeout=cfg.request_timeout_s
        )
        if resp.status_code == 400:
            fallback_payload = {k: v for k, v in payload.items() if k != "response_format"}
            resp = await self._client.post(
                url, json=fallback_payload, headers=headers, timeout=cfg.request_timeout_s
            )
        resp.raise_for_status()

        try:
            body = resp.json()
            choices = body.get("choices") or []
            content = str(choices[0]["message"]["content"] or "")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ValueError("Malformed or empty VLM completion response.") from exc
        if not content.strip():
            raise ValueError("Malformed or empty VLM completion response.")
        return response_model.model_validate_json(_extract_json_text(content))

    async def classify(
        self, image_path: Path, forced_label: ScreenshotKind | None = None
    ) -> ScreenshotClassification:
        """Stage 1: fast classification on a downscaled ~768px image."""
        if forced_label is not None:
            return ScreenshotClassification(kind=forced_label, confidence=1.0)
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
            model=self._cfg.stage2_model.strip() or self._cfg.vision_model,
        )


# ---------------------------------------------------------------------------
# Canonicalization & Sanity Validation
# ---------------------------------------------------------------------------


def _snap_name(raw: str, candidates: list[str], cutoff: float = 0.82) -> tuple[str, bool]:
    """Fuzzy-snap an OCR string to a canonical catalog name."""
    cleaned = raw.strip()
    if not candidates:
        return cleaned, True
    lookup = {c.lower(): c for c in candidates}
    if cleaned.lower() in lookup:
        return lookup[cleaned.lower()], True
    matches = difflib.get_close_matches(cleaned.lower(), list(lookup.keys()), n=1, cutoff=cutoff)
    if matches:
        return lookup[matches[0]], True
    return cleaned, False


def _snap_refinery_method(raw: str, candidates: list[str]) -> tuple[str, bool]:
    """Snap either short refinery slugs ('dinyx') or full names ('Dinyx Solventation')."""
    snapped, ok = _snap_name(raw, candidates, cutoff=0.78)
    if ok or not candidates:
        return snapped, ok
    cleaned_tokens = raw.strip().lower().split()
    if not cleaned_tokens:
        return raw.strip(), False
    lead = cleaned_tokens[0]
    for cand in candidates:
        cand_tokens = cand.lower().split()
        if cand_tokens and cand_tokens[0] == lead:
            return cand, True
    first_words = [c.lower().split()[0] for c in candidates if c.split()]
    matches = difflib.get_close_matches(lead, first_words, n=1, cutoff=0.80)
    if matches:
        target = matches[0]
        for cand in candidates:
            cand_tokens = cand.lower().split()
            if cand_tokens and cand_tokens[0] == target:
                return cand, True
    return raw.strip(), False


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
                            flags.append(f"row[{idx}]:price_outlier:{snapped_comm}:{field_name}={val}")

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
                snapped_m, m_ok = _snap_refinery_method(row["method"], dictionaries.refinery_methods)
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


def _resolve_actor_profile(
    conn: sqlite3.Connection, owner_key: str
) -> tuple[str, str | None, str | None]:
    """Return ``(actor_name, username, ts_nickname)`` for ``owner_key`` if present in ``users``."""
    try:
        has_users = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()
        if not has_users:
            return owner_key, None, None
        row = conn.execute(
            "SELECT username, ts_nickname FROM users WHERE id = ?",
            (owner_key,),
        ).fetchone()
    except sqlite3.Error:
        return owner_key, None, None
    if not row:
        return owner_key, None, None
    username = str(row[0] or "").strip() or None
    ts_nick = str(row[1] or "").strip() or None
    actor_name = ts_nick or username or owner_key
    return actor_name, username, ts_nick


def _normalize_ship_id(ship_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", ship_name.lower()).strip("_") or "unknown_ship"


def _slug_callsign(callsign: str) -> str:
    """Match economy.sync_ship_list_to_db's hangar owner slug."""
    return re.sub(r"[^a-z0-9_-]+", "_", callsign.lower()).strip("_")


def _existing_hangar_owner(conn: sqlite3.Connection, callsign: str | None) -> str | None:
    """Return a Ship_List profile key already stored for this pilot, if any."""
    name = (callsign or "").strip()
    if not name:
        return None
    slug = _slug_callsign(name)
    row = conn.execute(
        """
        SELECT owner_key FROM hangar_profiles
        WHERE lower(COALESCE(callsign, '')) = lower(?)
           OR (? != '' AND lower(owner_key) = lower(?))
        ORDER BY CASE WHEN lower(owner_key) = lower(?) THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (name, slug, slug, slug),
    ).fetchone()
    return str(row["owner_key"]) if row else None


def _matching_work_order_id(
    conn: sqlite3.Connection,
    *,
    item_name: str,
    created_by: str,
    ingest_job_id: int,
    order_index: int,
    now: int,
    exclude_ids: set[int],
) -> int | None:
    rows = conn.execute(
        """
        SELECT id, lines_json, created_at FROM work_orders
        WHERE item_name = ? AND created_by = ?
        ORDER BY id DESC
        LIMIT 20
        """,
        (item_name, created_by),
    ).fetchall()
    for row in rows:
        row_id = int(row["id"])
        if row_id in exclude_ids:
            continue
        try:
            lines = json.loads(row["lines_json"] or "[]")
        except json.JSONDecodeError:
            lines = []
        if isinstance(lines, list) and any(
            isinstance(item, dict) and item.get("ingest_job_id") == ingest_job_id for item in lines
        ):
            if any(
                isinstance(item, dict)
                and item.get("ingest_job_id") == ingest_job_id
                and int(item.get("order_index", 0)) == order_index
                for item in lines
            ):
                return row_id
            continue
        try:
            recent = int(row["created_at"]) >= now - _MERGE_WINDOW_S
        except (TypeError, ValueError):
            recent = False
        if recent:
            return row_id
    return None


def _matching_open_logistics_id(
    conn: sqlite3.Connection,
    *,
    job_type: str,
    title: str,
    created_by: str,
    ingest_job_id: int,
    now_window_expr: str,
    origin: str | None,
    destination: str | None,
    work_order_id: int | None = None,
    exclude_ids: set[int] | None = None,
) -> int | None:
    rows = conn.execute(
        """
        SELECT id FROM logistics_jobs
        WHERE job_type = ? AND title = ? AND status = 'OPEN'
          AND COALESCE(created_by, '') = ?
          AND COALESCE(origin_terminal, '') = COALESCE(?, '')
          AND COALESCE(destination_terminal, '') = COALESCE(?, '')
          AND (
              (ingest_job_id = ? AND (? IS NULL OR work_order_id = ?))
              OR created_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
          )
        ORDER BY id DESC
        LIMIT 10
        """,
        (
            job_type,
            title,
            created_by,
            origin,
            destination,
            ingest_job_id,
            work_order_id,
            work_order_id,
            now_window_expr,
        ),
    ).fetchall()
    blocked = exclude_ids or set()
    for row in rows:
        row_id = int(row["id"])
        if row_id not in blocked:
            return row_id
    return None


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
    actor_name, _username, ts_nickname = _resolve_actor_profile(conn, owner_key)
    matched_user = _username is not None or ts_nickname is not None

    if kind == ScreenshotKind.COMMODITY_TERMINAL:
        now = _unix_now()
        existing = conn.execute(
            """
            SELECT id, prices_json
            FROM economy_terminal_snapshots
            WHERE created_by IN (?, ?)
              AND terminal_name = ?
              AND (
                    (batch_id IS NOT NULL AND batch_id = ? AND received_at >= ?)
                    OR received_at >= ?
                  )
            ORDER BY id DESC
            LIMIT 1
            """,
            (
                owner_key,
                actor_name,
                payload["terminal_name"],
                batch_id,
                now - _BATCH_MERGE_WINDOW_S,
                now - _MERGE_WINDOW_S,
            ),
        ).fetchone()

        if existing:
            merged_by_comm = {
                str(row["commodity"]).lower(): row for row in json.loads(existing["prices_json"])
            }
            for row in payload.get("prices", []):
                merged_by_comm[str(row["commodity"]).lower()] = row
            conn.execute(
                """
                UPDATE economy_terminal_snapshots
                SET prices_json = ?, received_at = ?, status = ?, ingest_job_id = ?
                WHERE id = ?
                """,
                (
                    json.dumps(list(merged_by_comm.values())),
                    now,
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
                actor_name,
                ingest_job_id,
                batch_id,
            ),
        )
        return {"table": "economy_terminal_snapshots", "inserted_id": cur.lastrowid}

    if kind == ScreenshotKind.ASOP_HANGAR:
        now = _unix_now()
        ship_owner = _existing_hangar_owner(conn, ts_nickname) or owner_key
        if ship_owner == owner_key:
            if matched_user:
                display_name = ts_nickname or _username
                conn.execute(
                    """
                    INSERT INTO hangar_profiles (owner_key, callsign, display_name, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(owner_key) DO UPDATE SET
                        callsign = COALESCE(hangar_profiles.callsign, excluded.callsign),
                        display_name = COALESCE(hangar_profiles.display_name, excluded.display_name),
                        updated_at = excluded.updated_at
                    """,
                    (owner_key, ts_nickname, display_name, now),
                )
            else:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO hangar_profiles (owner_key, updated_at)
                    VALUES (?, ?)
                    """,
                    (owner_key, now),
                )

        aggregated: dict[str, dict[str, Any]] = {}
        for ship in payload.get("ships", []):
            ship_id = _normalize_ship_id(str(ship["ship_name"]))
            qty = max(1, int(ship.get("qty", 1)))
            location = ship.get("location") or payload.get("terminal_location")
            hull_status = ship.get("hull_status", "UNKNOWN")
            if ship_id in aggregated:
                aggregated[ship_id]["qty"] += qty
                if location and not aggregated[ship_id]["location"]:
                    aggregated[ship_id]["location"] = location
                if hull_status != "UNKNOWN":
                    aggregated[ship_id]["hull_status"] = hull_status
            else:
                aggregated[ship_id] = {
                    "ship_name": ship["ship_name"],
                    "qty": qty,
                    "hull_status": hull_status,
                    "location": location,
                }

        for ship_id, info in aggregated.items():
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
                    qty = excluded.qty,
                    source = 'ocr_asop',
                    hull_status = excluded.hull_status,
                    last_seen_location = COALESCE(excluded.last_seen_location, user_ships.last_seen_location),
                    updated_at = excluded.updated_at
                """,
                (
                    ship_owner,
                    ship_id,
                    info["ship_name"],
                    info["qty"],
                    now,
                    info["hull_status"],
                    info["location"],
                ),
            )
        return {"table": "user_ships", "upserted_count": len(aggregated)}

    if kind == ScreenshotKind.REFINERY_ORDER:
        created_jobs: list[int] = []
        station = payload["station_name"]
        now = _unix_now()
        window_expr = f"-{_MERGE_WINDOW_S} seconds"
        claimed_wo_ids: set[int] = set()
        claimed_lj_ids: set[int] = set()
        for order_idx, order in enumerate(payload.get("orders", [])):
            title = f"Refined {order['ore_type']} ({station})"
            stamped = dict(order)
            stamped["ingest_job_id"] = ingest_job_id
            stamped["order_index"] = order_idx
            yield_scu = int(round(order.get("yield_scu") or 0))
            wo_id = _matching_work_order_id(
                conn,
                item_name=title,
                created_by=actor_name,
                ingest_job_id=ingest_job_id,
                order_index=order_idx,
                now=now,
                exclude_ids=claimed_wo_ids,
            )
            if wo_id is None:
                wo_cur = conn.execute(
                    """
                    INSERT INTO work_orders (item_name, qty, lines_json, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        title,
                        yield_scu,
                        json.dumps([stamped]),
                        actor_name,
                        now,
                    ),
                )
                wo_id = int(wo_cur.lastrowid or 0)
            else:
                conn.execute(
                    """
                    UPDATE work_orders
                    SET qty = ?, lines_json = ?
                    WHERE id = ?
                    """,
                    (yield_scu, json.dumps([stamped]), wo_id),
                )
            claimed_wo_ids.add(wo_id)
            if order.get("ready_for_pickup"):
                pickup_title = (
                    f"Refinery Pickup: {order['yield_scu']:.0f} SCU {order['ore_type']} @ {station}"
                )
                existing_job = _matching_open_logistics_id(
                    conn,
                    job_type="REFINERY_PICKUP",
                    title=pickup_title,
                    created_by=actor_name,
                    ingest_job_id=ingest_job_id,
                    now_window_expr=window_expr,
                    origin=station,
                    destination=None,
                    work_order_id=wo_id,
                    exclude_ids=claimed_lj_ids,
                )
                if existing_job is None:
                    lj_cur = conn.execute(
                        """
                        INSERT INTO logistics_jobs (
                            job_type, title, status, priority, work_order_id, ingest_job_id,
                            commodity, qty_scu, origin_terminal, min_cargo_scu, created_by
                        )
                        VALUES ('REFINERY_PICKUP', ?, 'OPEN', 'NORMAL', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pickup_title,
                            wo_id,
                            ingest_job_id,
                            order["ore_type"],
                            order["yield_scu"],
                            station,
                            yield_scu,
                            actor_name,
                        ),
                    )
                    if lj_cur.lastrowid is not None:
                        lj_id = int(lj_cur.lastrowid)
                        created_jobs.append(lj_id)
                        claimed_lj_ids.add(lj_id)
                else:
                    conn.execute(
                        """
                        UPDATE logistics_jobs
                        SET work_order_id = ?, ingest_job_id = ?, commodity = ?,
                            qty_scu = ?, origin_terminal = ?, min_cargo_scu = ?
                        WHERE id = ?
                        """,
                        (
                            wo_id,
                            ingest_job_id,
                            order["ore_type"],
                            order["yield_scu"],
                            station,
                            yield_scu,
                            existing_job,
                        ),
                    )
                    claimed_lj_ids.add(existing_job)
        return {"table": "work_orders", "created_logistics_jobs": created_jobs}

    if kind == ScreenshotKind.CONTRACT_HAULING:
        qty = payload.get("qty_scu")
        window_expr = f"-{_MERGE_WINDOW_S} seconds"
        title = payload["title"]
        min_cargo = int(round(qty)) if qty is not None else None
        existing_job = _matching_open_logistics_id(
            conn,
            job_type="COMMODITY_HAUL",
            title=title,
            created_by=actor_name,
            ingest_job_id=ingest_job_id,
            now_window_expr=window_expr,
            origin=payload.get("origin_terminal"),
            destination=payload.get("destination_terminal"),
        )
        if existing_job is not None:
            conn.execute(
                """
                UPDATE logistics_jobs
                SET ingest_job_id = ?, commodity = ?, qty_scu = ?, origin_terminal = ?,
                    destination_terminal = ?, payout_auec = ?, min_cargo_scu = ?,
                    max_box_size_scu = ?, notes = ?
                WHERE id = ?
                """,
                (
                    ingest_job_id,
                    payload.get("commodity"),
                    qty,
                    payload.get("origin_terminal"),
                    payload.get("destination_terminal"),
                    payload.get("payout_auec"),
                    min_cargo,
                    payload.get("max_box_size_scu"),
                    payload.get("notes"),
                    existing_job,
                ),
            )
            return {
                "table": "logistics_jobs",
                "inserted_id": existing_job,
                "merged_id": existing_job,
                "deduplicated": True,
            }
        cur = conn.execute(
            """
            INSERT INTO logistics_jobs (
                job_type, title, status, priority, ingest_job_id, commodity, qty_scu,
                origin_terminal, destination_terminal, payout_auec, min_cargo_scu,
                max_box_size_scu, notes, created_by
            )
            VALUES ('COMMODITY_HAUL', ?, 'OPEN', 'NORMAL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title,
                ingest_job_id,
                payload.get("commodity"),
                qty,
                payload.get("origin_terminal"),
                payload.get("destination_terminal"),
                payload.get("payout_auec"),
                min_cargo,
                payload.get("max_box_size_scu"),
                payload.get("notes"),
                actor_name,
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
        self._schema_ensured = False
        self._allowed_upload_roots: set[Path] = {self._runner._cfg.uploads_dir.resolve()}

    def update_runner_config(self, config: VisionOcrConfig) -> None:
        self._allowed_upload_roots.add(config.uploads_dir.resolve())
        updater = getattr(self._runner, "update_config", None)
        if callable(updater):
            updater(config)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            if not self._schema_ensured:
                conn.execute("PRAGMA journal_mode = WAL")
                ensure_ingest_schema(conn)
                conn.commit()
                self._schema_ensured = True
            yield conn
            conn.commit()
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            raise
        finally:
            conn.close()

    def _recover_pending_ids_sync(self) -> list[int]:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'PENDING', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE status = 'PROCESSING'
                """
            )
            rows = conn.execute(
                "SELECT id FROM ingest_jobs WHERE status = 'PENDING' ORDER BY id ASC"
            ).fetchall()
        return [int(row["id"]) for row in rows]

    async def start(self) -> None:
        """Recover stale PROCESSING / unfinished PENDING jobs and start the worker loop."""
        pending_ids = await asyncio.to_thread(self._recover_pending_ids_sync)
        existing_queued = set(self._queue._queue)  # type: ignore[attr-defined]
        for job_id in pending_ids:
            if job_id not in existing_queued:
                await self._queue.put(job_id)
                existing_queued.add(job_id)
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
        """Persist upload, deduplicate non-FAILED jobs by owner+SHA-256, and enqueue."""
        response, should_queue = await asyncio.to_thread(
            self._enqueue_file_sync,
            owner_key,
            source_channel,
            file_bytes,
            filename,
            uploads_dir,
            batch_id,
        )
        if should_queue:
            await self._queue.put(response.ingest_job_id)
        return response

    def _enqueue_file_sync(
        self,
        owner_key: str,
        source_channel: str,
        file_bytes: bytes,
        filename: str,
        uploads_dir: Path,
        batch_id: str | None,
    ) -> tuple[IngestUploadResponse, bool]:
        """Hash, validate, and write the upload off the event loop. Returns (response, queue?)."""
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError(f"Unsupported screenshot extension: {ext}")
        if not file_bytes:
            raise ValueError("Screenshot file is empty.")
        if not _has_valid_image_magic(file_bytes):
            raise ValueError("Invalid or unsupported image file header.")

        sha256 = hashlib.sha256(file_bytes).hexdigest()
        uploads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._allowed_upload_roots.add(uploads_dir.resolve())
        dest_path = uploads_dir / f"{sha256}{ext}"

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT id, batch_id, status
                FROM ingest_jobs
                WHERE screenshot_sha256 = ? AND owner_key = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (sha256, owner_key),
            ).fetchone()
            if existing and str(existing["status"]) != IngestStatus.FAILED.value:
                if str(existing["status"]) != IngestStatus.REJECTED.value and not dest_path.is_file():
                    _atomic_write_if_missing(dest_path, file_bytes)
                return (
                    IngestUploadResponse(
                        ingest_job_id=int(existing["id"]),
                        batch_id=existing["batch_id"],
                        screenshot_sha256=sha256,
                        status=IngestStatus(existing["status"]),
                        deduplicated=True,
                    ),
                    False,
                )

            _atomic_write_if_missing(dest_path, file_bytes)

            if existing and str(existing["status"]) == IngestStatus.FAILED.value:
                job_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE ingest_jobs
                    SET batch_id = ?,
                        source_channel = ?,
                        file_path = ?,
                        status = 'PENDING',
                        detected_kind = NULL,
                        environment = NULL,
                        classifier_conf = NULL,
                        flags_json = NULL,
                        raw_json = NULL,
                        canonical_json = NULL,
                        error_message = NULL,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ?
                    """,
                    (batch_id, source_channel, str(dest_path), job_id),
                )
            else:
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

        return (
            IngestUploadResponse(
                ingest_job_id=job_id,
                batch_id=batch_id,
                screenshot_sha256=sha256,
                status=IngestStatus.PENDING,
                deduplicated=False,
            ),
            True,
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
        job = await asyncio.to_thread(self._claim_pending_job, job_id)
        if job is None:
            return

        image_path = Path(job["file_path"])
        try:
            # Stage 1: Fast Classification
            cls = await self._runner.classify(image_path)
            if cls.kind == ScreenshotKind.UNKNOWN:
                await self._mark_job_async(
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
                commit_info = await asyncio.to_thread(
                    self._auto_commit_extracted,
                    job,
                    job_id,
                    cls.kind,
                    cls.environment,
                    cls.confidence,
                    extracted.model_dump_json(),
                    canonical,
                )
                await self._emit(
                    "ingest_committed",
                    {"ingest_job_id": job_id, "kind": cls.kind, **commit_info},
                )
            else:
                await self._mark_job_async(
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

        except (httpx.HTTPError, ValidationError, ValueError, OSError, RuntimeError) as exc:
            await self._mark_job_async(
                job_id,
                status=IngestStatus.FAILED,
                error_message=str(exc)[:500],
            )
            await self._emit("ingest_failed", {"ingest_job_id": job_id, "error": str(exc)})
        except Exception as exc:
            logger.exception("Unexpected OCR failure for ingest_job_id=%s", job_id)
            await self._mark_job_async(
                job_id,
                status=IngestStatus.FAILED,
                error_message=str(exc)[:500],
            )
            await self._emit("ingest_failed", {"ingest_job_id": job_id, "error": str(exc)})

    def _claim_pending_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM ingest_jobs WHERE id = ?", (job_id,)).fetchone()
            if not job or job["status"] != IngestStatus.PENDING:
                return None
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'PROCESSING', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (job_id,),
            )
            return dict(job)

    def _auto_commit_extracted(
        self,
        job: dict[str, Any],
        job_id: int,
        kind: ScreenshotKind,
        environment: GameEnvironment,
        confidence: float,
        raw_json: str,
        canonical: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect() as conn:
            commit_info = commit_canonical_payload(
                conn,
                ingest_job_id=job_id,
                owner_key=job["owner_key"],
                kind=kind,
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
                    kind,
                    environment,
                    confidence,
                    raw_json,
                    json.dumps(canonical),
                    job_id,
                ),
            )
            return commit_info

    async def _mark_job_async(self, *args: Any, **kwargs: Any) -> None:
        await asyncio.to_thread(self._mark_job, *args, **kwargs)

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
# Review Helper & FastAPI Router Factory
# ---------------------------------------------------------------------------


def _safe_unlink_upload(worker: OcrIngestWorker, sha256: str, file_path: str) -> bool:
    """Delete an unreferenced upload blob only if it resides in an allowed uploads root."""
    if not file_path or not sha256:
        return False
    try:
        target = Path(file_path).resolve()
    except OSError:
        return False
    ext = target.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS or target.name != f"{sha256}{ext}":
        return False
    if not any(target.is_relative_to(root) for root in worker._allowed_upload_roots):
        logger.warning("Refusing to unlink upload outside allowed roots: %s", target)
        return False
    target.unlink(missing_ok=True)
    return True


def _apply_ingest_review_sync(
    worker: OcrIngestWorker,
    ingest_job_id: int,
    decision: IngestReviewDecision,
    reviewer_key: str,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Atomically approve or reject a ``NEEDS_REVIEW`` ingest job. Runs off the event loop."""
    result: dict[str, Any]
    event_name: str
    event_payload: dict[str, Any]

    with worker._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT * FROM ingest_jobs WHERE id = ?", (ingest_job_id,)).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="Ingest job not found.")

        if str(job["status"]) != IngestStatus.NEEDS_REVIEW.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ingest job is not awaiting review.",
            )

        if decision.action == "reject":
            cur = conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'REJECTED', reviewed_by = ?,
                    reviewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ? AND status = 'NEEDS_REVIEW'
                """,
                (reviewer_key, ingest_job_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Ingest job is not awaiting review.",
                )
            sha256 = str(job["screenshot_sha256"] or "")
            file_path = str(job["file_path"] or "")
            live = conn.execute(
                """
                SELECT 1 FROM ingest_jobs
                WHERE screenshot_sha256 = ? AND status != 'REJECTED'
                LIMIT 1
                """,
                (sha256,),
            ).fetchone()
            if live is None:
                _safe_unlink_upload(worker, sha256, file_path)
            event_name = "ingest_rejected"
            event_payload = {"ingest_job_id": ingest_job_id}
            result = {"ingest_job_id": ingest_job_id, "status": IngestStatus.REJECTED}
        else:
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
                stored = str(job["canonical_json"] or "").strip()
                if not stored:
                    raise HTTPException(
                        status_code=400,
                        detail="Corrected payload is required when stored payload is empty.",
                    )
                try:
                    raw_payload = json.loads(stored)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="Stored payload is not valid JSON.",
                    ) from exc
            try:
                validated = model_cls.model_validate(raw_payload)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Payload does not match the screenshot kind.",
                ) from exc
            canonical, _flags = canonicalize_and_validate(
                validated, worker._dictionaries_provider()
            )
            payload = canonical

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
            cur = conn.execute(
                """
                UPDATE ingest_jobs
                SET detected_kind = ?, canonical_json = ?, status = 'VERIFIED',
                    reviewed_by = ?, reviewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ? AND status = 'NEEDS_REVIEW'
                """,
                (kind, json.dumps(payload), reviewer_key, ingest_job_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Ingest job is not awaiting review.",
                )
            event_name = "ingest_verified"
            event_payload = {"ingest_job_id": ingest_job_id, **commit_info}
            result = {"ingest_job_id": ingest_job_id, "status": IngestStatus.VERIFIED, **commit_info}

    return result, event_name, event_payload


async def apply_ingest_review(
    worker: OcrIngestWorker,
    ingest_job_id: int,
    decision: IngestReviewDecision,
    reviewer_key: str,
) -> dict[str, Any]:
    """Approve or reject a ``NEEDS_REVIEW`` job without blocking the event loop."""
    result, event_name, event_payload = await asyncio.to_thread(
        _apply_ingest_review_sync,
        worker,
        ingest_job_id,
        decision,
        reviewer_key,
    )
    await worker._emit(event_name, event_payload)
    return result


def create_ingest_router(
    *,
    worker: OcrIngestWorker | None = None,
    get_worker: Callable[[], OcrIngestWorker | None] | None = None,
    uploads_dir: Path,
    get_current_owner_key: Callable[..., str],
    require_analyst_owner_key: Callable[..., str],
) -> APIRouter:
    """Build the `/api/v1/ingest` FastAPI router using Moneypenny's auth deps."""
    router = APIRouter(prefix="/api/v1/ingest", tags=["ocr-ingest"])

    def _resolve_worker() -> OcrIngestWorker:
        current = get_worker() if get_worker is not None else worker
        if current is None or (current._task is not None and current._task.done()):
            raise HTTPException(status_code=503, detail="OCR ingest worker is unavailable.")
        return current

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
        if not files or len(files) > MAX_BATCH_FILES:
            raise HTTPException(
                status_code=400,
                detail=f"Upload between 1 and {MAX_BATCH_FILES} screenshots per request.",
            )
        clean_batch = (batch_id or "").strip() or None
        clean_channel = (source_channel or "").strip() or "operator_console"
        resolved_batch = clean_batch or (uuid.uuid4().hex if len(files) > 1 else None)

        current = _resolve_worker()
        staged: list[tuple[str, bytes]] = []
        total_bytes = 0
        for upload in files:
            filename = upload.filename or "upload.png"
            ext = Path(filename).suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported screenshot extension: {ext}",
                )
            content = await upload.read(MAX_SCREENSHOT_BYTES + 1)
            if len(content) > MAX_SCREENSHOT_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Screenshot exceeds 16 MB.",
                )
            if not content:
                raise HTTPException(status_code=400, detail="Screenshot file is empty.")
            if not _has_valid_image_magic(content):
                raise HTTPException(
                    status_code=400,
                    detail="Screenshot is not a valid PNG, JPEG, or WEBP file.",
                )
            total_bytes += len(content)
            if total_bytes > MAX_BATCH_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Screenshot batch exceeds 64 MB.",
                )
            staged.append((filename, content))

        responses: list[IngestUploadResponse] = []
        for filename, content in staged:
            try:
                res = await current.enqueue_file(
                    owner_key=owner_key,
                    source_channel=clean_channel,
                    file_bytes=content,
                    filename=filename,
                    uploads_dir=uploads_dir,
                    batch_id=resolved_batch,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid screenshot file or parameters.") from exc
            responses.append(res)
        return responses

    @router.post("/review/{ingest_job_id}")
    async def review_ingest_job(
        ingest_job_id: int,
        decision: IngestReviewDecision,
        reviewer_key: str = Depends(require_analyst_owner_key),
    ) -> dict[str, Any]:
        return await apply_ingest_review(_resolve_worker(), ingest_job_id, decision, reviewer_key)

    return router
