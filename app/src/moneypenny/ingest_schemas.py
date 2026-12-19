"""Pydantic/enum models for the two-stage Vision OCR ingest pipeline.

Derived from how the spec uses them across classification, extraction,
canonicalization, commit, the router, and the worker.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class GameEnvironment(StrEnum):
    LIVE = "LIVE"
    PTU = "PTU"
    UNKNOWN = "UNKNOWN"


class ScreenshotKind(StrEnum):
    COMMODITY_TERMINAL = "COMMODITY_TERMINAL"
    ASOP_HANGAR = "ASOP_HANGAR"
    REFINERY_ORDER = "REFINERY_ORDER"
    CONTRACT_HAULING = "CONTRACT_HAULING"
    UNKNOWN = "UNKNOWN"


class IngestStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    AUTO_COMMITTED = "AUTO_COMMITTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    FAILED = "FAILED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class ScreenshotClassification(BaseModel):
    kind: ScreenshotKind = ScreenshotKind.UNKNOWN
    environment: GameEnvironment = GameEnvironment.UNKNOWN
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class CommodityPriceRow(BaseModel):
    commodity: str
    price_buy: float | None = Field(default=None, ge=0.0)
    price_sell: float | None = Field(default=None, ge=0.0)
    scu_stock: float | None = Field(default=None, ge=0.0)
    max_scu: float | None = Field(default=None, ge=0.0)
    supply_status: str | None = None
    demand_status: str | None = None
    box_sizes_scu: list[float] = Field(default_factory=list)
    row_confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class CommodityTerminalExtraction(BaseModel):
    terminal_name: str
    terminal_type: str | None = None
    environment: GameEnvironment = GameEnvironment.UNKNOWN
    game_version: str | None = None
    prices: list[CommodityPriceRow] = Field(default_factory=list)


class AsopShipRow(BaseModel):
    ship_name: str
    location: str | None = None
    hull_status: str = "UNKNOWN"
    qty: int = Field(default=1, ge=1)
    row_confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class AsopHangarExtraction(BaseModel):
    terminal_location: str | None = None
    ships: list[AsopShipRow] = Field(default_factory=list)


class RefineryOrderRow(BaseModel):
    ore_type: str
    method: str | None = None
    yield_scu: float = Field(default=0.0, ge=0.0)
    fee_auec: float | None = Field(default=None, ge=0.0)
    minutes_remaining: float | None = Field(default=None, ge=0.0)
    ready_for_pickup: bool = False
    row_confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class RefineryOrderExtraction(BaseModel):
    station_name: str
    orders: list[RefineryOrderRow] = Field(default_factory=list)


class ContractHaulingExtraction(BaseModel):
    title: str
    commodity: str | None = None
    qty_scu: float | None = Field(default=None, ge=0.0)
    origin_terminal: str | None = None
    destination_terminal: str | None = None
    payout_auec: float | None = Field(default=None, ge=0.0)
    max_box_size_scu: float | None = Field(default=None, ge=0.0)
    notes: str | None = None


class IngestUploadResponse(BaseModel):
    ingest_job_id: int
    batch_id: str | None = None
    screenshot_sha256: str
    status: IngestStatus
    deduplicated: bool = False


class IngestReviewDecision(BaseModel):
    action: Literal["approve", "reject"]
    corrected_kind: ScreenshotKind | None = None
    corrected_payload: dict[str, Any] | None = None
