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
from datetime import UTC, datetime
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


# ── Fleet Readiness & !crew Wing Planner (`E2`) ──────────────────────────────

_SHIP_ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "mining": ("prospector", "mole", "arrastra", "orion", "golem", "roc"),
    "salvage": ("vulture", "reclaimer", "fortune"),
    "cargo": (
        "c2",
        "hercules",
        "caterpillar",
        "hull",
        "ironclad",
        "raft",
        "freelancer max",
        "starlancer max",
        "zeus cl",
        "taurus",
    ),
    "medical": ("cutlass red", "apollo", "c8r", "pisces", "endeavor", "terrpin medic", "nursa"),
    "interdiction": ("mantis", "cutlass blue", "guardian qi", "antares", "scorpius antares"),
    "stealth": ("eclipse", "sabre", "prowler", "ghost", "firebird", "razor ex"),
    "gunship": (
        "hammerhead",
        "redeemer",
        "perseus",
        "polaris",
        "idris",
        "carrack",
        "corsair",
        "constellation",
        "retaliator",
        "paladin",
        "starlancer tac",
    ),
    "combat": (
        "gladius",
        "arrow",
        "f7",
        "hornet",
        "f8c",
        "lightning",
        "vanguard",
        "ares",
        "ion",
        "inferno",
        "scorpius",
        "hurricane",
        "buccaneer",
        "defender",
        "fury",
        "guardian",
    ),
}

_MISSION_PROFILES: dict[str, list[tuple[str, int]]] = {
    "mining": [("mining", 2), ("cargo", 1), ("combat", 1)],
    "salvage": [("salvage", 2), ("cargo", 1), ("combat", 1)],
    "cargo": [("cargo", 2), ("combat", 2), ("interdiction", 1)],
    "hauling": [("cargo", 2), ("combat", 2)],
    "bounty": [("combat", 2), ("interdiction", 1), ("gunship", 1)],
    "stealth": [("stealth", 3), ("interdiction", 1)],
    "medical": [("medical", 2), ("combat", 2)],
    "combat": [("gunship", 1), ("combat", 3), ("interdiction", 1), ("medical", 1)],
}


def classify_ship_role(ship_name: str, notes: str | None = None) -> str:
    hay = f"{ship_name} {notes or ''}".lower()
    for role, keywords in _SHIP_ROLE_KEYWORDS.items():
        if any(kw in hay for kw in keywords):
            return role
    return "multirole"


def plan_wing_composition(
    db: Database,
    mission: str,
    online_nicknames: list[str] | None = None,
) -> dict[str, Any]:
    """Match online TeamSpeak pilots (or full org roster if none online) to an optimal SC wing."""
    fleet = db.list_fleet()
    if not fleet:
        return {
            "ok": False,
            "mission": mission,
            "assignments": [],
            "summary": "No org ships synced yet (`Ship_List.md`).",
        }

    online_lower = {n.strip().lower() for n in (online_nicknames or []) if n.strip()}
    online_fleet = [
        r
        for r in fleet
        if str(r["owner_name"]).strip().lower() in online_lower
        or str(r["owner_key"]).lower() in online_lower
    ]
    using_online = bool(online_fleet)
    pool = online_fleet if using_online else fleet

    m_key = next((k for k in _MISSION_PROFILES if k in mission.lower()), "combat")
    wanted = _MISSION_PROFILES[m_key]

    assigned_owners: set[str] = set()
    assignments: list[dict[str, str]] = []

    for req_role, slots in wanted:
        filled = 0
        for row in pool:
            if filled >= slots:
                break
            owner = str(row["owner_name"])
            if owner in assigned_owners:
                continue
            role = classify_ship_role(str(row["ship_name"]), row.get("notes"))
            if role == req_role:
                assigned_owners.add(owner)
                assignments.append({"pilot": owner, "ship": str(row["ship_name"]), "role": req_role})
                filled += 1

    # Fill remaining available pilots with their flagship/first hull
    for row in pool:
        if len(assignments) >= 6:
            break
        owner = str(row["owner_name"])
        if owner in assigned_owners:
            continue
        assigned_owners.add(owner)
        role = classify_ship_role(str(row["ship_name"]), row.get("notes"))
        assignments.append({"pilot": owner, "ship": str(row["ship_name"]), "role": role})

    scope_label = "online TeamSpeak pilots" if using_online else "org roster (no matched TS pilots online)"
    lines = [f"- **{a['pilot']}** -> {a['ship']} *({a['role']})*" for a in assignments]
    summary = (
        f"Wing plan for **{mission or m_key}** ({scope_label}):\n" + "\n".join(lines)
        if lines
        else f"No candidate ships available for `{mission}`."
    )
    return {
        "ok": bool(assignments),
        "mission": mission or m_key,
        "profile": m_key,
        "online_matched": using_online,
        "assignments": assignments,
        "summary": summary,
    }


TERMINAL_OCR_PROMPT = (
    "Extract Star Citizen commodity or refinery terminal pricing from this screenshot as strict JSON: "
    '{"terminal_name": "<station/terminal>", "type": "commodity", "game_version": "4.1", '
    '"prices": [{"commodity": "<name>", "price_buy": <number_or_null>, '
    '"price_sell": <number_or_null>, "scu_stock": <number_or_null>}]}'
)


class EconomyService:
    """Unified Star Citizen Economy service backed by SQLite snapshots, TTL cache, and official APIs."""

    def __init__(self, db: Database, settings: EconomySettings, secrets: Secrets) -> None:
        self.db = db
        self.settings = settings
        self.secrets = secrets
        self._client = httpx.AsyncClient(timeout=12.0)

    async def ingest_terminal_screenshot(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        llm: Any,
        source: str = "vision_ocr",
        created_by: str | None = None,
    ) -> dict[str, Any] | None:
        """Extract live terminal prices from a screenshot via multimodal LLM (`E2`)."""
        import hashlib

        extracted = await llm.vision_extract_json(image_bytes, mime_type, TERMINAL_OCR_PROMPT)
        if not extracted:
            return None
        raw_prices = extracted.get("prices")
        if not isinstance(raw_prices, list) or not raw_prices:
            return None
        clean_prices: list[dict[str, Any]] = []
        for item in raw_prices[:60]:
            if not isinstance(item, dict):
                continue
            cname = str(item.get("commodity") or item.get("name") or "").strip()
            if not cname:
                continue
            clean_prices.append(
                {
                    "commodity": cname,
                    "price_buy": item.get("price_buy"),
                    "price_sell": item.get("price_sell"),
                    "scu_stock": item.get("scu_stock"),
                }
            )
        if not clean_prices:
            return None
        terminal_name = str(extracted.get("terminal_name") or "Captured Terminal").strip()
        snap_type = str(extracted.get("type") or "commodity").strip().lower()
        game_ver = str(extracted.get("game_version") or "4.1").strip()
        sha = hashlib.sha256(image_bytes).hexdigest()
        snap_id = self.db.insert_terminal_snapshot(
            source=source,
            terminal_name=terminal_name,
            snap_type=snap_type,
            prices=clean_prices,
            game_version=game_ver,
            screenshot_sha256=sha,
            created_by=created_by,
        )
        return {
            "id": snap_id,
            "terminal_name": terminal_name,
            "count": len(clean_prices),
            "prices": clean_prices,
        }

    async def lookup_trade_commodity(self, commodity: str) -> dict[str, Any]:
        # 1. Check fresh org-captured terminal OCR snapshots first!
        snaps = self.db.list_terminal_snapshots(commodity, limit=5)
        snap_rows: list[dict[str, Any]] = []
        for s in snaps:
            for p in s.get("prices", []):
                snap_rows.append(
                    {
                        "terminal_name": f"{s['terminal_name']} (OCR)",
                        "price_buy": p.get("price_buy"),
                        "price_sell": p.get("price_sell"),
                        "scu_stock": p.get("scu_stock"),
                    }
                )
        if snap_rows:
            return {"source": "terminal_ocr", "commodity": commodity, "prices": snap_rows[:10]}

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

    async def lookup_trade_routes(self, query: str = "", limit: int = 5) -> dict[str, Any]:
        """Query sc-trade.tools crowdsource commodity routes with offline snapshot spread fallback."""
        q = query.strip().lower()
        cache_key = f"routes:{q}"
        cached = self.db.cache_get("sc_trade", cache_key)
        if isinstance(cached, list) and cached:
            return {"source": "cache", "routes": cached[:limit]}

        try:
            url = f"{self.settings.sc_trade_base_url.rstrip('/')}/crowdsource/commodity-routes"
            res = await self._client.get(url)
            if res.status_code == 200:
                raw = res.json()
                items = raw.get("data", raw) if isinstance(raw, dict) else raw
                if isinstance(items, list):
                    norm_routes: list[dict[str, Any]] = []
                    for row in items:
                        if not isinstance(row, dict):
                            continue
                        comm = str(row.get("commodity") or row.get("commodity_name") or "").strip()
                        origin = str(row.get("origin") or row.get("origin_name") or row.get("from") or "").strip()
                        dest = str(row.get("destination") or row.get("destination_name") or row.get("to") or "").strip()
                        try:
                            buy = float(row.get("buy") or row.get("price_buy") or row.get("buy_price") or 0)
                            sell = float(row.get("sell") or row.get("price_sell") or row.get("sell_price") or 0)
                            profit = float(row.get("profit_per_scu") or row.get("profit") or (sell - buy))
                        except (TypeError, ValueError):
                            continue
                        if not comm or (
                            q and q not in comm.lower() and q not in origin.lower() and q not in dest.lower()
                        ):
                            continue
                        norm_routes.append(
                            {
                                "commodity": comm,
                                "origin": origin or "Unknown",
                                "destination": dest or "Unknown",
                                "buy": round(buy, 2),
                                "sell": round(sell, 2),
                                "profit_per_scu": round(profit, 2),
                            }
                        )
                    if norm_routes:
                        norm_routes.sort(key=lambda r: -r["profit_per_scu"])
                        self.db.cache_set("sc_trade", cache_key, norm_routes[:25], self.settings.cache_ttl_minutes * 60)
                        return {"source": "sc_trade", "routes": norm_routes[:limit]}
        except Exception as exc:
            log.debug("sc-trade routes lookup failed: %s", exc)

        # Offline fallback: derive best buy->sell spreads from local OCR snapshots + cached UEX medians.
        snaps = self.db.list_terminal_snapshots(query or None, limit=30)
        by_comm: dict[str, tuple[list[tuple[str, float]], list[tuple[str, float]]]] = {}
        for snap in snaps:
            tname = str(snap.get("terminal_name") or "Terminal")
            for p in snap.get("prices") or []:
                cname = str(p.get("commodity") or "").strip()
                if not cname:
                    continue
                if q and q not in cname.lower():
                    continue
                buys, sells = by_comm.setdefault(cname, ([], []))
                try:
                    pb = float(p["price_buy"]) if p.get("price_buy") is not None else 0.0
                except (TypeError, ValueError):
                    pb = 0.0
                try:
                    ps = float(p["price_sell"]) if p.get("price_sell") is not None else 0.0
                except (TypeError, ValueError):
                    ps = 0.0
                if pb > 0:
                    buys.append((tname, pb))
                if ps > 0:
                    sells.append((tname, ps))

        medians = self.db.cached_uex_median_prices()
        fallback_routes: list[dict[str, Any]] = []
        for cname, (buys, sells) in by_comm.items():
            if not buys:
                continue
            origin_name, min_buy = min(buys, key=lambda x: x[1])
            if sells:
                dest_name, max_sell = max(sells, key=lambda x: x[1])
            elif cname.lower() in medians:
                dest_name, max_sell = "UEX Median", float(medians[cname.lower()])
            else:
                continue
            if min_buy > 0 and max_sell > min_buy:
                fallback_routes.append(
                    {
                        "commodity": cname,
                        "origin": origin_name,
                        "destination": dest_name,
                        "buy": round(min_buy, 2),
                        "sell": round(max_sell, 2),
                        "profit_per_scu": round(max_sell - min_buy, 2),
                    }
                )
        if fallback_routes:
            fallback_routes.sort(key=lambda r: -r["profit_per_scu"])
            return {"source": "local_snapshots", "routes": fallback_routes[:limit]}
        return {"source": "unavailable", "routes": []}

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
                        "scm_speed": v.get("scm_speed") or (v.get("speed") or {}).get("scm"),
                        "shield_hp": v.get("shield_hp"),
                        "hull_hp": v.get("health") or v.get("hull_hp"),
                    }
                    self.db.cache_set("sc_wiki", key, summary, self.settings.cache_ttl_minutes * 60)
                    return summary
        except Exception as exc:
            log.debug("sc-wiki lookup failed: %s", exc)
        return None

    async def run_patch_diff(self, *, patch_label: str = "", llm: Any = None) -> dict[str, Any]:
        """Compare current commodity prices and org fleet ship specs against stored baselines."""
        today_iso = datetime.now(UTC).date().isoformat()
        label = patch_label.strip() or today_iso

        async def _embed_one(text: str) -> list[float] | None:
            if llm is None or not getattr(getattr(llm, "settings", None), "enabled", False):
                return None
            try:
                vecs = await llm.embed([text])
                return vecs[0] if vecs else None
            except Exception as exc:
                log.debug("Patch diff embedding skipped: %s", exc)
                return None

        # 1. Gather current commodity prices (UEX /commodities -> OCR snapshots -> ORE_CATALOG).
        current_commodities: dict[str, tuple[str, float]] = {}
        headers = {}
        if self.secrets.uex_api_key:
            headers["Authorization"] = f"Bearer {self.secrets.uex_api_key}"
        try:
            res = await self._client.get(
                f"{self.settings.uex_base_url.rstrip('/')}/commodities",
                headers=headers,
            )
            if res.status_code == 200:
                for row in res.json().get("data") or []:
                    if not isinstance(row, dict):
                        continue
                    cname = str(row.get("name") or row.get("commodity_name") or "").strip()
                    raw_p = row.get("price_sell") or row.get("price_buy")
                    try:
                        val = float(raw_p)
                    except (TypeError, ValueError):
                        continue
                    if cname and val > 0:
                        current_commodities[cname.lower()] = (cname, val)
        except Exception as exc:
            log.debug("UEX commodities patch-diff fetch failed: %s", exc)

        if not current_commodities:
            for ore in ORE_CATALOG:
                current_commodities[ore.name.lower()] = (ore.name, float(ore.base_value_auec_per_scu))
            for snap in self.db.list_terminal_snapshots(limit=40):
                for p in snap.get("prices") or []:
                    cname = str(p.get("commodity") or "").strip()
                    raw_p = p.get("price_sell") if p.get("price_sell") is not None else p.get("price_buy")
                    try:
                        val = float(raw_p)
                    except (TypeError, ValueError):
                        continue
                    if cname and val > 0:
                        current_commodities[cname.lower()] = (cname, val)

        seeded = 0
        diffs: list[dict[str, Any]] = []
        comm_baselines = self.db.get_patch_baselines("commodity")
        if not comm_baselines:
            for key, (name, price) in current_commodities.items():
                self.db.upsert_patch_baseline("commodity", key, label, {"name": name, "price": price})
                seeded += 1
        else:
            for key, (name, price) in current_commodities.items():
                prev_row = comm_baselines.get(key)
                if prev_row is None:
                    self.db.upsert_patch_baseline("commodity", key, label, {"name": name, "price": price})
                    seeded += 1
                    continue
                old_price = float(prev_row["payload"].get("price") or 0.0)
                if old_price > 0 and abs(price - old_price) / old_price >= 0.10:
                    pct = ((price - old_price) / old_price) * 100.0
                    subj = f"PatchDiff:{name}"
                    fact = (
                        f"[{label}] {name} reference price shifted {pct:+.1f}% "
                        f"({old_price:g} -> {price:g} aUEC/SCU)."
                    )
                    self.db.expire_kg_facts_by_subject(subj, today_iso)
                    emb = await _embed_one(f"{subj}: {fact}")
                    self.db.add_kg_fact(subj, fact, valid_from=today_iso, embedding=emb)
                    self.db.upsert_patch_baseline("commodity", key, label, {"name": name, "price": price})
                    diffs.append({"kind": "commodity", "entity": name, "old": old_price, "new": price, "fact": fact})

        # 2. Check up to 20 distinct fleet ships for spec changes.
        ship_names = sorted(
            {str(r["ship_name"]).strip() for r in self.db.list_fleet() if str(r.get("ship_name") or "").strip()}
        )[:20]
        ship_baselines = self.db.get_patch_baselines("ship")
        stat_keys = ("cargo_scu", "scm_speed", "shield_hp", "hull_hp", "crew_max")
        for sname in ship_names:
            specs = await self.lookup_ship_specs(sname)
            if not specs:
                continue
            skey = sname.lower()
            trimmed = {k: specs.get(k) for k in stat_keys}
            prev_ship = ship_baselines.get(skey)
            if prev_ship is None:
                self.db.upsert_patch_baseline("ship", skey, label, {"name": sname, **trimmed})
                seeded += 1
                continue
            changes: list[str] = []
            for k in stat_keys:
                old_v = prev_ship["payload"].get(k)
                new_v = trimmed.get(k)
                if new_v is not None and old_v != new_v:
                    changes.append(f"{k}: {old_v} -> {new_v}")
            if changes:
                subj = f"PatchDiff:{sname}"
                fact = f"[{label}] {sname} specs updated ({'; '.join(changes)})."
                self.db.expire_kg_facts_by_subject(subj, today_iso)
                emb = await _embed_one(f"{subj}: {fact}")
                self.db.add_kg_fact(subj, fact, valid_from=today_iso, embedding=emb)
                self.db.upsert_patch_baseline("ship", skey, label, {"name": sname, **trimmed})
                diffs.append({"kind": "ship", "entity": sname, "changes": changes, "fact": fact})

        return {
            "patch_label": label,
            "seeded": seeded,
            "diffs": diffs,
            "kg_facts_added": len(diffs),
        }

    async def close(self) -> None:
        await self._client.aclose()
