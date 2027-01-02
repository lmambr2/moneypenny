"""Star Citizen domain pack: terminal OCR, economy, crew, and ops."""

from __future__ import annotations

from moneypenny.profiles.base import BaseOCRResult, DomainProfile


class CommodityTerminalOCR(BaseOCRResult):
    terminal_name: str | None = None
    commodity: str | None = None
    price_auec: int | None = None


class ASOPTerminalOCR(BaseOCRResult):
    station: str | None = None
    ship_name: str | None = None
    claim_status: str | None = None


class CargoManifestOCR(BaseOCRResult):
    ship_name: str | None = None
    commodity: str | None = None
    scu: float | None = None


STAR_CITIZEN_PROFILE = DomainProfile(
    name="star_citizen",
    persona_prompt=(
        "Domain: Star Citizen org operations. Use hangar, commodity, refinery, "
        "crew, and ops facts already in context. Do not invent prices or ships."
    ),
    command_groups=frozenset({"economy", "crew", "ops"}),
    mcp_tool_groups=frozenset({"economy", "crew", "ops"}),
    vision_routes={
        "commodity_terminal": CommodityTerminalOCR,
        "asop_terminal": ASOPTerminalOCR,
        "cargo_manifest": CargoManifestOCR,
    },
    drop_labels=frozenset({"menu", "loading_screen", "chat_only"}),
)
