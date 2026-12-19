# Vision OCR Screenshot Ingest Design

This document summarizes the shipped two-stage Vision OCR ingest pipeline implemented in:

- [`app/src/moneypenny/ingest_schemas.py`](../app/src/moneypenny/ingest_schemas.py) — Pydantic extraction/review contracts with non-negative / positive bounds.
- [`app/src/moneypenny/ocr_ingest.py`](../app/src/moneypenny/ocr_ingest.py) — image validation and Pillow preprocessing, two-stage OpenAI-compatible vision runner, canonicalization, domain commits, background worker, atomic review helper, and `/api/v1/ingest` FastAPI router.
- [`app/src/moneypenny/db/schema.sql`](../app/src/moneypenny/db/schema.sql) and [`app/src/moneypenny/db/store.py`](../app/src/moneypenny/db/store.py) — additive schema migration (`ensure_ingest_schema`), snapshot visibility, and read helpers for `ingest_jobs`, `logistics_jobs`, and cached UEX median prices.
- [`app/src/moneypenny/runtime.py`](../app/src/moneypenny/runtime.py) and [`app/src/moneypenny/web/app.py`](../app/src/moneypenny/web/app.py) — settings hot-reload, seeded canonical dictionaries, JSON API routes, and HTMX operator console handlers.

## Pipeline Stages

1. **Upload & Atomic Batch Validation**:
   - JSON API: `POST /api/v1/ingest/screenshot` (202 Accepted, requires `trade` right + CSRF).
   - Operator console HTMX handler: `POST /actions/economy/ingest-screenshots` (returns HTML-escaped `.flash` fragment).
   - Validates the entire batch (1–20 files, `.png`/`.jpg`/`.jpeg`/`.webp`, non-empty, `<= 16 MiB` each using bounded reads) before writing any file or DB row.
   - Blank `source_channel` defaults to `"operator_console"`.
   - Uploads are stored content-addressed under `data/ingest_uploads/{sha256}{ext}` (`0700` directory) using atomic sibling temp file + `os.replace` only when absent.
   - Deduplication is scoped to `(owner_key, screenshot_sha256)`; prior `FAILED` jobs are reset to `PENDING` so transient VLM outages can be retried.

2. **Two-Stage Local Vision Runner (`VisionOcrRunner`)**:
   - Validates PNG/JPEG/WEBP magic headers and preprocesses with Pillow (`exif_transpose`, `RGB` conversion, `LANCZOS` resize, mild contrast/sharpness boost on Stage 2).
   - Normalizes `llm_base_url` to include `/v1` and respects `llm.enabled` plus hot-reloads via `AppRuntime.reload_settings()`.
   - Stage 1 (`classify`): downscaled to `768px` max edge to select `COMMODITY_TERMINAL`, `ASOP_HANGAR`, `REFINERY_ORDER`, `CONTRACT_HAULING`, or `UNKNOWN`.
   - Stage 2 (`extract`): up to `1920px` max edge using category-specific extraction prompts and strict JSON schemas (`additionalProperties: false`). If a backend returns HTTP `400` for `response_format`, retries once without `response_format` and extracts the JSON object.

3. **Canonicalization & Validation**:
   - `AppRuntime._ocr_dictionaries_provider()` seeds commodities from `ORE_CATALOG`, common Star Citizen trade goods (`DEFAULT_SC_COMMODITIES`), and snapshot history; terminals from `DEFAULT_SC_TERMINALS` and snapshot history; ships from `list_fleet()`; and `uex_median_prices` from non-expired `economy_cache` UEX entries.
   - Refinery methods match full names and short slugs (`Dinyx Solventation`, `Ferron Exchange`, `Pyrometric Chromalysis`, `Cormack Method`, `Thermonatic Deposition`, `XCR Reaction`, `Electrostarolysis`, `Kazen Winnowing`, `Gaskin Process`).
   - Flags unmatched names, empty rows, row confidence `< 0.80`, and prices deviating `> 35%` from cached UEX medians.

4. **Commit & Status Transitions**:
   - Jobs transition `PENDING -> PROCESSING -> AUTO_COMMITTED | NEEDS_REVIEW | FAILED`.
   - `worker.start()` recovers stale `PROCESSING` jobs back to `PENDING` on restart; unexpected exceptions in `_process_job()` mark the job `FAILED` rather than stranding it in `PROCESSING`.
   - Analyst review (`POST /api/v1/ingest/review/{ingest_job_id}` and HTMX `POST /actions/economy/ingest-review/{ingest_job_id}`) requires `Role.ANALYST`, runs inside `BEGIN IMMEDIATE`, enforces `WHERE id = ? AND status = 'NEEDS_REVIEW'` (returning `409` otherwise), validates corrected/stored payloads against the target model (rejecting empty payloads on approve with `400`), and transitions `NEEDS_REVIEW -> VERIFIED | REJECTED`.

## Target Tables & Contracts

- `economy_terminal_snapshots`: unix-second `captured_at`/`received_at`, `id_terminal = 0`, `status IN ('active', 'auto_committed', 'verified')` exposed by `Database.list_terminal_snapshots()`. Same-terminal snapshots merge within 120 seconds (or 3600 seconds for matching `batch_id`).
- `hangar_profiles` & `user_ships`: resolves web `user_id` to `ts_nickname`/`username` when present (leaving profile identity blank rather than copying raw `owner_key` UUIDs when unmatched), normalizes `ship_id` with `[^a-z0-9]+`, aggregates duplicate hulls within a screenshot, and updates `qty = excluded.qty` on conflict.
- `work_orders`: stores `lines_json` as a 1-element JSON list `[order]` and resolves `created_by` to the human-readable actor name.
- `logistics_jobs`: stores `REFINERY_PICKUP` and `COMMODITY_HAUL` rows including `max_box_size_scu`, surfaced via `Database.list_logistics_jobs()` and `/economy`.

## Events

Worker and review transitions publish `ocr_ingest:<event>` on `AppRuntime.events`: `ingest_committed`, `ingest_needs_review`, `ingest_failed`, `ingest_verified`, and `ingest_rejected`.
