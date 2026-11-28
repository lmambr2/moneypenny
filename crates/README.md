# Rust bot workspace (`crates/`)

Production Rust workspace for the Moneypenny TeamSpeak 6 bot. Serves the Vue 3
SPA (`bot/web/dist/`) and talks to optional HTTP sidecars (`services/`).
Legacy Node bot source is archived at git tag `archive/node-bot-final`.

Full architecture & cutover notes: **[docs/rust-rewrite.md](../docs/rust-rewrite.md)**.

```bash
cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path crates/Cargo.toml --workspace
cargo run --manifest-path crates/Cargo.toml -p moneypenny   # binds 127.0.0.1:3000 by default
cargo run --manifest-path crates/Cargo.toml -p mp-ts --example join --features tsclient-rs
```

| Crate | Owns |
|-------|------|
| `moneypenny` | Binary: boot, watchdog, SIGINT/SIGTERM, `BotLoop`, TS6 file-drop poller, `!move`/`!follow` |
| `mp-config` | `.env` + `config.json` defaults, merge-write persistence |
| `mp-db` | SQLite (`rusqlite`), canonical `schema.sql`, users/sessions/audit, tags, ratings, memory, KG, work orders |
| `mp-rights` | Default-deny rank gating (UID / server-group / channel-group, chat + voice scopes) |
| `mp-audio` | `NativeOpus` (libopus), voice/music Opus encode/decode, PCM RMS / speech detection |
| `mp-ts` | Native TS6 client (`tsclient-rs`), reconnect scheduler, chat fragmentation, HTTP WebQuery |
| `mp-music` | Local library + ID3 enrichment, YouTube (`yt-dlp` + library save), SSRF-guarded streams, ffmpeg → 20 ms Opus player, queue, speech duck/park |
| `mp-control` | Frozen `COMMAND_MANIFEST` (67 commands), parser, deterministic executor, LLM `tool_map`, `BrainDisposer` |
| `mp-brain` | OpenAI-compatible HTTP client, SSE streaming, 4 h TTL rolling chat history, fallback/delegate routing, `POST /v1/turn` transport |
| `mp-rag` | Heading-first chunking, frontmatter classification, embeddings, TurboVec REST / in-memory store, doctrine ingest, MemPalace + KG |
| `mp-voice` | Per-speaker Opus decode → energy VAD, watchword/KWS gate, HTTP Whisper STT + Piper TTS clients |
| `mp-radio` | `RadioDirector`, format clock, smart rotation, async local+YouTube seeding, prerecorded + Piper TTS bumper factory |
| `mp-economy` | 38-ore seed catalog, 6 refinery methods, work orders, live `sc-craft` / UEX / `sc-trade` HTTP + disk cache refresh |
| `mp-mcp` | MCP tool catalog, constant-time Bearer auth, `HIGH_IMPACT` / confirmation policy, live TS moderation bridge |
| `mp-http` | Axum server: 147 frozen OpenAPI endpoints, cookies, CSRF, rate limits, static Vue SPA, `/ws`, `/v1/turn`, `/mcp` |
