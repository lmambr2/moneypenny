# Moneypenny v2 — MCP Station & Operations Control

Use the `moneypenny` JSON-RPC 2.0 MCP server (`POST /mcp`) when controlling TeamSpeak music, autonomous radio, rank-gated doctrine RAG, Star Citizen economy/hangars/wing planning, or live operation AAR scribing.

## Tool Catalog (30 Tools) & Policy

1. **Inspect before mutating:** Call `status`, `np`, or `queue` before changing playback or channels.
2. **Transport & Library (`play`, `add`, `skip`, `pause`, `resume`, `stop`, `vol`, `playlist`, `radio`, `lyrics`, `rate`):**
   - `stop`, `pause`, `resume`, and `skip` execute in a single call with zero confirmation delay.
   - Use `playlist` (`list`, `create <name>`, `show <name>`, `add <name> [query]`, `remove <name> <pos>`, `play <name>`, `delete <name>`) for saved queues.
3. **Doctrine, Memory & Ops Scribe (`ask`, `analyst`, `doctrine`, `remember`, `recall`, `forget`, `kg`, `op`):**
   - Use `doctrine` or `ask` for rank-gated org knowledge; use `analyst` for deep 31B synthesis.
   - Use `op` (`start <name>`, `note <text>`, `status`, `end`) to record per-speaker Whisper comms and compile Typst PDF After-Action Reports into `doctrine/aars/`.
4. **Star Citizen Economy & Fleet (`mine`, `refine`, `trade`, `ships`, `crew`, `workorder`):**
   - `trade` queries org-captured Vision OCR terminal snapshots first, then UEX / seed catalog.
   - `crew` matches online TeamSpeak pilots against `Ship_List.md` hangars for a mission profile (`mining`, `salvage`, `cargo`, `combat`, `bounty`, `stealth`, `medical`).
5. **High-Impact Confirmation (`kick`, `moveall`, `blacklist`):**
   - Destructive moderation tools return `NEEDS_CONFIRMATION` unless invoked with `"confirmed": true` after explicit operator approval.

## Authentication

Every `/mcp` request requires `Authorization: Bearer <MCP_TOKEN>` (validated in constant time via `hmac.compare_digest`). Never guess or log tokens on `401`.
