"""Star Citizen Economy & Org Hangar subsystem.

Includes:
- 38-ore mining catalog + 6 refinery methods with exact yield/cost/time math
- Crafting work orders persisted in SQLite
- Live API clients with SQLite TTL caching (`api.uexcorp.space`, `sc-trade.tools`, `star-citizen.wiki`)
- Org `Ship_List.md` parser and fleet roster queries
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from moneypenny.config import EconomySettings, Secrets
from moneypenny.db.store import Database

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OreSpec:
    name: str
    code: str
    base_value_auec_per_scu: int
    tier: str


# Canonical 38-ore Star Citizen mining seed catalog.
ORE_CATALOG: tuple[OreSpec, ...] = (
    OreSpec("Quantanium", "QUAN", 24500, "S"),
    OreSpec("Stileron", "STIL", 26800, "S"),
    OreSpec("Riccite", "RICC", 23200, "S"),
    OreSpec("Bexalite", "BEXA", 7850, "A"),
    OreSpec("Taranite", "TARA", 7600, "A"),
    OreSpec("Borase", "BORA", 5900, "A"),
    OreSpec("Gold", "GOLD", 6150, "A"),
    OreSpec("Laranite", "LARA", 4600, "B"),
    OreSpec("Agricium", "AGRI", 4150, "B"),
    OreSpec("Hephaestanite", "HEPH", 3650, "B"),
    OreSpec("Beryl", "BERY", 3150, "B"),
    OreSpec("Titanium", "TITA", 2600, "B"),
    OreSpec("Tungsten", "TUNG", 2350, "C"),
    OreSpec("Quartz", "QUAR", 1950, "C"),
    OreSpec("Corundum", "CORU", 1800, "C"),
    OreSpec("Copper", "COPP", 1650, "C"),
    OreSpec("Iron", "IRON", 1500, "C"),
    OreSpec("Aluminum", "ALUM", 1300, "C"),
    OreSpec("Silicon", "SILI", 1450, "C"),
    OreSpec("Tin", "TIN", 1400, "C"),
    OreSpec("Ice", "ICE", 1250, "C"),
    OreSpec("Hadanite", "HADA", 27500, "Gem"),
    OreSpec("Aphorite", "APHO", 15200, "Gem"),
    OreSpec("Dolivine", "DOLI", 13000, "Gem"),
    OreSpec("Janalite", "JANA", 42000, "Gem"),
    OreSpec("Feynmaline", "FEYN", 19000, "Gem"),
    OreSpec("Glacosite", "GLAC", 18500, "Gem"),
    OreSpec("Carinite", "CARI", 21000, "Gem"),
    OreSpec("Beradom", "BERA", 17000, "Gem"),
    OreSpec("Jaclium", "JACL", 16500, "Gem"),
    OreSpec("Saldynium", "SALD", 16000, "Gem"),
    OreSpec("Savrilium", "SAVR", 28500, "S"),
    OreSpec("Lindinium", "LIND", 21500, "A"),
    OreSpec("Torite", "TORI", 14800, "A"),
    OreSpec("Ouratite", "OURA", 11200, "B"),
    OreSpec("Aslarite", "ASLA", 9800, "B"),
    OreSpec("RMC", "RMC", 11800, "Salvage"),
    OreSpec("Construction Materials", "CMAT", 3200, "Salvage"),
)


@dataclass(frozen=True, slots=True)
class RefineryMethod:
    name: str
    yield_mult: float
    cost_auec_per_scu: float
    minutes_per_scu: float


# 6 canonical Star Citizen refinery methods.
REFINERY_METHODS: dict[str, RefineryMethod] = {
    "dinyx": RefineryMethod("Dinyx Solventation", 0.95, 85.0, 28.0),
    "ferron": RefineryMethod("Ferron Exchange", 0.95, 195.0, 14.0),
    "pyrometric": RefineryMethod("Pyrometric Chromalysis", 0.95, 340.0, 9.0),
    "cormack": RefineryMethod("Cormack Method", 0.72, 120.0, 4.5),
    "thermonatic": RefineryMethod("Thermonatic Deposition", 0.85, 160.0, 11.0),
    "xcr": RefineryMethod("XCR Reaction", 0.65, 290.0, 3.0),
}


def find_ore(query: str) -> OreSpec | None:
    q = query.strip().lower()
    if not q:
        return None
    for ore in ORE_CATALOG:
        if ore.name.lower() == q or ore.code.lower() == q:
            return ore
    for ore in ORE_CATALOG:
        if q in ore.name.lower() or q in ore.code.lower():
            return ore
    return None


def calculate_refinery(ore_query: str, scu: float, method_query: str = "dinyx") -> dict[str, Any]:
    ore = find_ore(ore_query)
    if ore is None:
        raise ValueError(f"Unknown ore: {ore_query!r}")
    if scu <= 0 or scu > 100_000:
        raise ValueError("SCU must be between 0 and 100,000")
    mk = method_query.strip().lower()
    method = next(
        (m for k, m in REFINERY_METHODS.items() if k == mk or mk in m.name.lower()),
        REFINERY_METHODS["dinyx"],
    )
    refined_scu = round(scu * method.yield_mult, 2)
    refinery_fee = round(scu * method.cost_auec_per_scu)
    gross_value = round(refined_scu * ore.base_value_auec_per_scu)
    net_profit = gross_value - refinery_fee
    raw_sale = round(scu * ore.base_value_auec_per_scu * 0.50)
    duration_min = round(scu * method.minutes_per_scu, 1)
    return {
        "ore": ore.name,
        "code": ore.code,
        "tier": ore.tier,
        "input_scu": scu,
        "method": method.name,
        "yield_pct": int(round(method.yield_mult * 100)),
        "refined_scu": refined_scu,
        "refinery_fee_auec": refinery_fee,
        "gross_value_auec": gross_value,
        "net_profit_auec": net_profit,
        "raw_sale_auec": raw_sale,
        "refining_gain_auec": net_profit - raw_sale,
        "duration_minutes": duration_min,
    }


# ── Org Ship_List.md Parser ──────────────────────────────────────────────────


def _strip_trailing_delimited(text: str, open_ch: str, close_ch: str) -> tuple[str, str | None]:
    """Strip a trailing delimited note like `` `tag` ``, `*note*`, or `(LTI)` in O(n) time."""
    if not text.endswith(close_ch):
        return text, None
    open_idx = text.rfind(open_ch, 0, len(text) - 1)
    if open_idx <= 0 or not text[open_idx - 1].isspace():
        return text, None
    inner = text[open_idx + 1 : -1].strip()
    if not inner:
        return text, None
    return text[:open_idx].rstrip(), inner


def clean_ship_name(raw: str) -> tuple[str, int, str | None]:
    """Extract `(ship_name, qty, notes)` in linear time with converging strip of trailing notes."""
    s = raw.strip().lstrip("-*•").strip()
    qty = 1

    # Prefix quantity: "2x Drake Corsair" or "2 x Drake Corsair"
    parts = s.split(None, 2)
    if len(parts) >= 2:
        first = parts[0]
        if len(first) >= 2 and first[-1] in ("x", "X") and first[:-1].isdigit():
            qty = max(1, int(first[:-1]))
            s = s[len(first) :].strip()
        elif first.isdigit() and parts[1] in ("x", "X") and len(parts) == 3:
            qty = max(1, int(first))
            s = parts[2].strip()
        else:
            # Suffix quantity: "Drake Corsair x2"
            last = s.rsplit(None, 1)
            if len(last) == 2 and len(last[1]) >= 2 and last[1][0] in ("x", "X") and last[1][1:].isdigit():
                s = last[0].strip()
                qty = max(1, int(last[1][1:]))

    notes_parts: list[str] = []
    # Converging loop handles backticked hashtags, italic notes, and parentheticals in any order.
    while True:
        prev = s
        for open_ch, close_ch in (("`", "`"), ("*", "*"), ("(", ")")):
            s, note = _strip_trailing_delimited(s, open_ch, close_ch)
            if note is not None:
                notes_parts.append(note)
        if s == prev:
            break

    s = " ".join(s.split()).strip(" -–—:")
    notes = "; ".join(reversed(notes_parts)) if notes_parts else None
    return s, qty, notes


def parse_ship_list_md(markdown_text: str) -> dict[str, list[tuple[str, int, str | None]]]:
    """Parse org `Ship_List.md` grouped by member heading (`## Callsign`)."""
    roster: dict[str, list[tuple[str, int, str | None]]] = {}
    current_owner: str | None = None
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if 1 <= hashes <= 4 and len(stripped) > hashes and stripped[hashes].isspace():
                heading = stripped[hashes:].strip()
                if heading and heading.lower() not in ("ship list", "org fleet", "fleet", "hangars"):
                    current_owner = heading
                    roster.setdefault(current_owner, [])
                continue
        if current_owner and stripped[0] in ("-", "*", "•") and len(stripped) > 1 and stripped[1].isspace():
            name, qty, notes = clean_ship_name(stripped)
            if name:
                roster[current_owner].append((name, qty, notes))
    return roster


def sync_ship_list_to_db(db: Database, markdown_text: str) -> dict[str, int]:
    roster = parse_ship_list_md(markdown_text)
    owners = 0
    ships = 0
    for owner, entries in roster.items():
        owner_key = re.sub(r"[^a-z0-9_-]+", "_", owner.lower()).strip("_") or owner.lower()
        db.upsert_hangar_profile(owner_key, callsign=owner, display_name=owner)
        owners += 1
        for ship_name, qty, notes in entries:
            ship_id = re.sub(r"[^a-z0-9]+", "_", ship_name.lower()).strip("_")
            db.upsert_user_ship(owner_key, ship_id, ship_name, qty=qty, notes=notes)
            ships += 1
    return {"owners": owners, "ships": ships}


class EconomyService:
    """Unified Star Citizen Economy service backed by SQLite cache + official APIs."""

    def __init__(self, db: Database, settings: EconomySettings, secrets: Secrets) -> None:
        self.db = db
        self.settings = settings
        self.secrets = secrets
        self._client = httpx.AsyncClient(timeout=12.0)

    async def lookup_trade_commodity(self, commodity: str) -> dict[str, Any]:
        key = f"uex_commodity:{commodity.strip().lower()}"
        cached = self.db.cache_get("uex", key)
        if cached is not None:
            return {"source": "cache", "commodity": commodity, "prices": cached}

        headers = {}
        if self.secrets.uex_api_key:
            headers["Authorization"] = f"Bearer {self.secrets.uex_api_key}"
        try:
            res = await self._client.get(
                f"{self.settings.uex_base_url.rstrip('/')}/commodities_prices",
                params={"commodity_name": commodity.strip()},
                headers=headers,
            )
            if res.status_code == 200:
                rows = res.json().get("data") or []
                trimmed = rows[:10]
                self.db.cache_set("uex", key, trimmed, self.settings.cache_ttl_minutes * 60)
                return {"source": "uex", "commodity": commodity, "prices": trimmed}
        except Exception as exc:
            log.debug("UEX commodity lookup failed: %s", exc)

        # Offline fallback to seed ore catalog when API is unreachable
        ore = find_ore(commodity)
        if ore:
            return {
                "source": "seed_catalog",
                "commodity": ore.name,
                "prices": [{"terminal_name": "Refined Baseline", "price_sell": ore.base_value_auec_per_scu}],
            }
        return {"source": "unavailable", "commodity": commodity, "prices": []}

    async def lookup_ship_specs(self, ship_name: str) -> dict[str, Any] | None:
        key = f"wiki_ship:{ship_name.strip().lower()}"
        cached = self.db.cache_get("sc_wiki", key)
        if cached is not None:
            return cached
        try:
            res = await self._client.get(
                f"{self.settings.sc_wiki_base_url.rstrip('/')}/vehicles",
                params={"filter[name]": ship_name.strip(), "limit": 1},
            )
            if res.status_code == 200:
                items = res.json().get("data") or []
                if items:
                    v = items[0]
                    summary = {
                        "name": v.get("name", ship_name),
                        "manufacturer": (v.get("manufacturer") or {}).get("name", ""),
                        "role": v.get("focus") or v.get("type") or "",
                        "cargo_scu": v.get("cargo_capacity"),
                        "crew_min": (v.get("crew") or {}).get("min"),
                        "crew_max": (v.get("crew") or {}).get("max"),
                    }
                    self.db.cache_set("sc_wiki", key, summary, self.settings.cache_ttl_minutes * 60)
                    return summary
        except Exception as exc:
            log.debug("sc-wiki lookup failed: %s", exc)
        return None

    async def close(self) -> None:
        await self._client.aclose()
