# Rust architecture & cutover status

Moneypenny's bot process is a **pure Rust** Cargo workspace in [`crates/`](../crates/).
The Vue 3 SPA ([`bot/web/`](../bot/web/)) and HTTP sidecars ([`services/`](../services/) —
Whisper, Piper, Ollama, TurboVec, MemPalace, Tidal/Spotify bridges) stay as-is.

**Cutover complete:** The legacy Node bot (`bot/src/`, `bot/packages/`, `bot/Dockerfile`)
was archived at annotated git tag **`archive/node-bot-final`** and removed from the
active tree. `docker-compose.yml` builds `bot` directly from [`crates/Dockerfile`](../crates/Dockerfile)
(3-stage build: Vue 3 SPA → `--locked` Rust release binary → slim Debian runtime).

---

## Why Rust

- Deterministic 20 ms Opus frame pacing without JS garbage-collection pauses
- Single static binary with native `rusqlite` + `libopus` (drops `better-sqlite3` & N-API builds)
- Strict type safety, bounded concurrency, and compile-time ownership across chat/voice/HTTP/radio

What deliberately stayed out of Rust: Vue 3 SPA (`bot/web/`), Whisper (`whisper.cpp`),
Piper TTS, Ollama, TurboVec, MemPalace, and stream bridges.

Product rule: **never put an LLM between a user and skip.**

---

## Crate map

| Crate | Owns | Status |
|-------|------|--------|
| `moneypenny` | Binary: boot, watchdog, SIGINT/SIGTERM, TS chat/voice/presence loop, disk file-drop poller, `!move`/`!follow` | **live** |
| `mp-config` | `.env` + `config.json` defaults + merge-write persistence (unknown keys preserved) | **live** |
| `mp-db` | `rusqlite`, canonical `schema.sql`, users/sessions/audit, history, tags, ratings, memory, KG, work orders | **live** |
| `mp-audio` | `NativeOpus` (libopus), Opus voice/music packet encode/decode, PCM RMS / speech frame check | **live** |
| `mp-ts` | Native TS6 client (`tsclient-rs` vendored), reconnect scheduler, >487 B chat fragmentation, HTTP WebQuery | **live** |
| `mp-http` | Axum: cookies, CSRF, rate limits, 147 frozen OpenAPI ops, Vue SPA, `/ws` live broadcasts, `POST /v1/turn`, `/mcp` | **live** |
| `mp-rights` | Default-deny `RightsEngine` (UID / server-group / channel-group, chat + voice scopes, exact web↔TS nick) | **live** |
| `mp-control` | Frozen `COMMAND_MANIFEST` (67 commands), parser, deterministic executor, LLM `tool_map`, `BrainDisposer` | **live** |
| `mp-music` | Local + ID3 enrichment, YouTube (`yt-dlp` + library save), SSRF-guarded streams, ffmpeg → 20 ms Opus player, speech duck/park | **live** |
| `mp-brain` | OpenAI-compat HTTP client, UTF-8 SSE streaming, 4 h TTL rolling chat history (`!newchat`/`--fresh`), fallback/delegate, `InProcessBrain` + `HttpBrain` | **live** |
| `mp-rag` | Heading-first chunking, frontmatter classification, embeddings, TurboVec REST / in-memory store, doctrine ingest, MemPalace + KG | **live** |
| `mp-voice` | Per-speaker Opus decode → energy VAD, watchword/KWS gate, HTTP Whisper STT + Piper TTS, under-music guards | **live** |
| `mp-radio` | `RadioDirector`, format clock, smart rotation, async local+YouTube seeding, prerecorded + Piper TTS bumpers + WAV cache pruning | **live** |
| `mp-economy` | 38-ore seed catalog, 6 refinery methods, work orders, live `sc-craft` / `api.uexcorp.space` / `sc-trade` HTTP + disk cache refresh | **live** |
| `mp-mcp` | Constant-time Bearer auth, JSON-RPC `POST /mcp` + REST `/mcp/tools*`, `HIGH_IMPACT` / confirmation policy, live TS moderation bridge | **live** |

---

## Invariants (enforced by tests)

1. **LLM proposes; bot disposes.** Tools re-enter the rights-gated deterministic path (`executeTools: false` never mutates state).
2. **Never put the model between a user and skip.** Playback transport is deterministic and fail-open.
3. **Default-deny `RightsEngine`.** UID / server-group / channel-group, deny wins, scope `voice | chat | both`, `superAdminUids` bypass, **exact** web↔TS nickname match.
4. **OpenAPI & CLI contract stability.** All 147 operations in [`crates/mp-http/fixtures/openapi-operations.json`](../crates/mp-http/fixtures/openapi-operations.json) and 67 commands in [`crates/mp-control/fixtures/command-manifest-names.json`](../crates/mp-control/fixtures/command-manifest-names.json) are locked by integration tests.
5. **English-only source.** [`crates/moneypenny/tests/english_only.rs`](../crates/moneypenny/tests/english_only.rs) scans `crates/` (excluding `vendor/`/`target/`) and `bot/web/src/`, decoding Unicode escapes.

---

## How to run

```bash
# Strict lint + full test suite
cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path crates/Cargo.toml --workspace

# Native debug run (binds 127.0.0.1:3000 by default)
cargo run --manifest-path crates/Cargo.toml -p moneypenny

# Read-only schema check against an existing bot/data directory
cargo run --manifest-path crates/Cargo.toml -p moneypenny -- --data-dir ./bot/data --check-schema
```

Needs: `rustc` 1.85+, `pkg-config`, `libopus-dev` (`mp-audio` default feature), `ffmpeg`, `yt-dlp`, `pandoc`.

### Docker / Podman

```bash
# Local x86_64 Docker
docker compose -f docker-compose.yml -f docker-compose.server.yml --profile core up -d --build

# Production server (rgbmasheen — rootless Podman)
./scripts/deploy-server.sh
```

---

## Live vs. intentionally deferred backlog

| Surface | Status | Notes |
|---------|--------|-------|
| TS6 UDP/Voice + HTTP WebQuery + reconnect + >487 B chat split + DM routing | **Live** | Operator hardware smoke on `rgbmasheen` pending deploy |
| Music: Local + YouTube (`yt-dlp` + MP3 save) + Streams (SSRF-guarded + Tidal/Spotify bridges) + Pause/Seek/Duck | **Live** | — |
| HTTP API (147 OpenAPI ops) + Vue 3 SPA + `/ws` live status + Settings hot-reload + Avatar upload | **Live** | — |
| LLM chat (`!ask`, `!analyst`/`!agent`), 4 h rolling history (`!newchat`/`--fresh`), SSE streaming, fallback & delegate | **Live** | — |
| RAG: Doctrine CRUD/upload/reformat/Pandoc `.docx`, TurboVec, MemPalace (`as_of`), KG (`!kg`, `!diary`), file-drop poller | **Live** | Cross-encoder reranker, claim-check, FS watcher, Typst/XeLaTeX PDF deferred |
| Voice: Per-speaker Opus decode, energy VAD, watchword/KWS, HTTP Whisper STT + Piper TTS (`en_GB-cori-medium`) | **Live** | In-process Silero ONNX VAD & streaming partial wake deferred |
| Radio: Format clock, smart rotation, async local+YT seeding, prerecorded + Piper TTS bumpers + WAV pruning | **Live** | Harmonic mixing, Icecast tee, Essentia analyzer deferred |
| Community: Roast (`!roast`/`!roastout`), Moves (`!move`/`!moveclient`/`!moveall`/`!follow`), Economy (38 ores/6 methods/UEX/sc-craft/sc-trade/work orders), MCP (`POST /mcp` JSON-RPC + REST + moderation) | **Live** | `sc-wiki` / `!ships` catalog lookup deferred |
| ACE-Step music generation (`!generate`, `/api/bot/ace-step/*`) | **Deferred** | Returns explicit 503 / refusal until Rust client is wired |
| Lyrics provider (`!lyrics`, `GET /api/music/lyrics/{id}`) | **Deferred** | Returns clean empty / "No lyrics" response |
| Multi-bot CRUD (`POST/DELETE /api/bot/{id}`) | **Deferred** | Single-process Rust bot manages the primary bot instance |
