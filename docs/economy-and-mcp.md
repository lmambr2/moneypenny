# Star Citizen Economy, Vision OCR, Wing Planner & MCP

## 1. Mining, Refining & Work Orders

- `!mine [ore]` — query the 38-ore Star Citizen catalog (Quantanium, Bexalite, Taranite, Gold, Salvage RMC/CM, etc.).
- `!refine <ore> <scu> [method]` — compute net refined SCU, fee, duration, and net profit vs. raw sale across all 6 refinery methods (`dinyx`, `ferron`, `pyrometric`, `cormack`, `thermonatic`, `xcr`).
- `!workorder [item qty | list | done <id> | clear]` — track active org crafting/refining work orders (also surfaced on the Live TeamSpeak HUD).
- `!patchdiff [label]` — compare current UEX/OCR commodity reference prices and up to 20 org fleet ship specs against stored `economy_patch_baselines`, expiring superseded `PatchDiff:*` Temporal KG facts automatically.

---

## 2. Vision OCR Terminal Pricer (`!trade`)

Commodity terminal prices go stale quickly on third-party sites after patches. Operators and members can:
1. Drop a `.png` / `.jpg` / `.webp` screenshot of an in-game commodity or refinery terminal into the TeamSpeak file-drop folder (`TS6_FILES_DIR`), **or**
2. Upload it under **Economy -> Vision OCR Terminal Pricer** (single-shot or multi-file background ingest worker) in the Operator Console.

Moneypenny extracts structured JSON pricing via your multimodal LLM (`llm.vision_model` / `llm.primary_model`), stores it in `economy_terminal_snapshots`, and prioritizes fresh org-captured OCR prices in `!trade <commodity>` ahead of cached UEX API and baseline catalog lookups. Use `!trade routes [query]` to query `sc-trade.tools` commodity routes with offline snapshot spread fallback.

---

## 3. Fleet Roster & `!crew` Wing Planner

Import your org's `Ship_List.md` via **Economy -> Sync Ship_List.md** or drop `Ship_List.md` into `TS6_FILES_DIR`.
- `!ships [filter | specs <hull>]` — search member hangars or fetch SC Wiki vehicle specs (`cargo_scu`, `crew_min`/`crew_max`, `scm_speed`, `shield_hp`, `hull_hp`).
- `!crew <mining|salvage|cargo|combat|bounty|stealth|medical>` — cross-references pilots currently online in TeamSpeak (with full-org roster fallback) against their synced hangar ships to recommend a balanced wing assignment.

---

## 4. Model Context Protocol (`/mcp`)

Enable under **Settings -> MCP (`/mcp`)** and set `MCP_TOKEN` in `~/.config/moneypenny/secrets.env`.
- Endpoint: `POST http://127.0.0.1:3000/mcp` (JSON-RPC 2.0: `initialize`, `ping`, `notifications/*`, `tools/list`, `tools/call`).
- Auth: `Authorization: Bearer <MCP_TOKEN>` (constant-time `hmac.compare_digest`).
- Exposes **37 tools** spanning playback, playlists, tags, Tidal HiFi (`tidal`), radio, doctrine RAG, personal memory, KG, Ops Scribe (`op`), Valheim mods (`valheim-mods`), operator skills (`skills`), Star Citizen economy (`mine`, `refine`, `trade`, `ships`, `crew`, `workorder`, `patchdiff`), tactical dispatch (`whisper`, `broadcast`), and TeamSpeak moderation.
- Transport tools (`stop`, `pause`, `resume`, `skip`) execute in one call; destructive moderation tools (`kick`, `moveall`, `blacklist`) require `"confirmed": true`.
