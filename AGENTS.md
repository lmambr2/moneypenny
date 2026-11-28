# Moneypenny — Agent Steering

This file guides AI coding assistants working in this repo. Follow it unless the user overrides it for a specific task.

**Default branch:** `master` is the GitHub default branch (there is no `main`). Legacy Node bot source is preserved at git tag `archive/node-bot-final` and removed from the active tree.

**Language policy:** English-only source (`crates/`, `bot/web/src`, `services/`). No Chinese platforms, APIs, or user-facing strings. Runtime data (song titles, etc.) may be any language. Enforced by [`crates/moneypenny/tests/english_only.rs`](./crates/moneypenny/tests/english_only.rs).

**Lint/format:**
- **Rust:** `cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings`
- **Vue SPA (`bot/web/`):** [Biome](https://biomejs.dev/) — `npm run lint` / `npm run lint:fix` (config `bot/web/biome.json`). **Does not replace `vue-tsc` or vitest.** See [docs/linting.md](./docs/linting.md).

---

## 0. System map — what this actually is

This is **not** "a frontend and a backend." It is a **multi-part system** with explicit owners. Fix bugs at the **owner** layer, not in a shim one level down.

**Target architecture (x86_64 Linux Server):** One Rust bot binary (`crates/moneypenny`), one Vue 3 SPA (`bot/web/`), and optional HTTP sidecars (`services/`, `docker-compose.yml` + `docker-compose.server.yml`). All Rockchip/SBC/RKLLM/RKNN/Orange Pi support has been retired.

### A. Bot process (Rust — `crates/`)

One long-lived binary (`crates/moneypenny`). Owns TeamSpeak 6 connectivity, music playback, AI, RAG, radio, economy, MCP, and the HTTP/WebSocket API.

| Subsystem | Crate | Owns |
|-----------|-------|------|
| **Binary & runtime** | `crates/moneypenny` | Boot, watchdog, SIGINT/SIGTERM, `BotLoop` (TS chat/voice/presence/auto-follow/poke/idle), disk file-drop poller (`file_drop.rs`), `moves.rs` |
| **Config** | `crates/mp-config` | `.env` + `config.json` load/defaults/merge-write (`LLM_URL`/`LLM_MODEL` with silent `RKLLAMA_*` env fallback) |
| **Database** | `crates/mp-db` | SQLite (`rusqlite`), canonical schema (`schema.sql`), users/sessions/audit, play history, track tags/ratings, memory, KG facts, work orders, ingested files |
| **Audio** | `crates/mp-audio` | `NativeOpus` (libopus), Opus voice/music packet encode/decode, PCM RMS / speech energy |
| **TS6 client** | `crates/mp-ts` | Native TS6 client (`tsclient-rs` vendored in `crates/vendor/tsclient-rs`), reconnect scheduler, chat fragmentation (≤487 B), HTTP WebQuery client (groups, move, channel list) |
| **Music & player** | `crates/mp-music` | `LocalProvider`, `YouTubeProvider` (`yt-dlp`), `StreamProvider` + SSRF `url_guard`, `MusicQueue`, `AudioPlayer` (ffmpeg → 20 ms Opus pacing, ducking, pause/seek), `ChannelSpeech`, `YtLibrary`, blacklist, ID3 enrichment |
| **Rights** | `crates/mp-rights` | Default-deny declarative rank gating (UID / server-group / channel-group, chat + voice scopes, exact web↔TS nickname link) |
| **Control router** | `crates/mp-control` | `COMMAND_MANIFEST` (67 frozen command names), command parser, deterministic `CommandExecutor`, LLM `tool_map`, `BrainDisposer` (LLM proposes; bot disposes after rights) |
| **Brain & LLM** | `crates/mp-brain` | OpenAI-compatible HTTP client (`OpenAiLlm`), SSE streaming, rolling per-user/channel chat history (4 h inactivity TTL, `!newchat`/`--fresh`), primary/fallback/delegate routing, `InProcessBrain` + remote `HttpBrain` (`/v1/turn`) |
| **RAG & memory** | `crates/mp-rag` | Heading-first chunking, frontmatter classification/validity, HTTP embeddings, `TurboVec` REST client + in-memory fallback, `DoctrineStore`, `MemPalaceClient`, temporal KG + per-user memory |
| **Voice pipeline** | `crates/mp-voice` | Per-speaker Opus decode → energy VAD (`SilenceSegmenter`), watchword/KWS gate, HTTP STT/TTS clients (`HttpSttClient`, `HttpTtsClient`), under-music command-shape guards |
| **Radio** | `crates/mp-radio` | `RadioDirector`, format clock, smart rotation, async seed pool (local + YouTube), prerecorded + Piper TTS bumper factory, cache pruning |
| **Economy** | `crates/mp-economy` | 38-ore seed catalog, 6 refinery methods, work orders, live `sc-craft` / `api.uexcorp.space` / `sc-trade` clients + disk cache refresh (no scrapers; `docs/economy.md`) |
| **MCP** | `crates/mp-mcp` | Tool catalog, Bearer token auth (constant-time), `HIGH_IMPACT` / `NEEDS_CONFIRMATION` policy, `LiveTsBridge` |
| **HTTP & WS API** | `crates/mp-http` | Axum router, 147 frozen OpenAPI operations (`fixtures/openapi-operations.json`), session cookies, CSRF, rate limits, static Vue SPA, `/ws` live broadcasts, `POST /v1/turn`, `/mcp` JSON-RPC + REST |

### B. Web UI (Vue 3 SPA — `bot/web/`)

Presentation only. Built to `bot/web/dist/` (and baked into `/app/web/dist` in `crates/Dockerfile`), served by `mp-http`.

- **Owns:** layout, forms, client-side state (`stores/`), calling `/api/*` and `/ws`
- **Does not own:** business rules, auth enforcement, playback, RAG, or TS protocol (Rust enforces all of that)
- **Rule:** keep Vue 3; do **not** port Vue to Leptos/Yew.

### C. Docker sidecars (separate containers — `docker-compose.yml`, `services/`)

Optional profiles. The bot reaches them via URLs in config/env — **not** in-process.

| Service | Profile | Contract |
|---------|---------|----------|
| `bot` | `core` | Rust `moneypenny` binary + baked Vue SPA (`crates/Dockerfile`) |
| `ollama` | `ollama` | OpenAI-compatible `/v1` LLM (Gemma 4 12B default; 31B opt-in) + embeddings |
| `stt-whisper`, `piper-tts` | `voice-server` | `services/stt-whisper-cpp` (Vulkan/CPU) + `services/piper-tts` (`en_GB-cori-medium`). See [docs/voice-backends.md](./docs/voice-backends.md). |
| `stt-mock` | `voice-dev` | CI-only STT stub |
| `turbovec` | `rag` | Vector DB (TurboQuant Qdrant-shaped REST) |
| `mempalace-bridge` | `memory` | Semantic memory + KG sidecar |
| `tidal-bridge` / `spotify-bridge` | `stream` (+ `spotify`) | HiFi stream resolve — [docs/stream-bridges.md](./docs/stream-bridges.md) |
| `teamspeak` | `server` | Optional TS6 server |
| MCP `/mcp` | bot (opt-in) | Agent tools (`MCP_ENABLED=1` + `MCP_TOKEN`; [docs/mcp-server.md](./docs/mcp-server.md)) |

### D. Repo orchestration (repo root — not runtime)

| Path | Owns |
|------|------|
| `install.sh`, `docker-compose.yml`, `docker-compose.server.yml`, `docker-compose.rootless-fix.yml` | Server deploy topology |
| `scripts/deploy-server.sh` | Production deploy to `rgbmasheen` (rootless Podman) |
| `scripts/` | CI validate, Phase 0 check, voice smoke, doctrine re-embed, tag scan, release packaging |
| `DESIGN.md`, `ROADMAP.md`, `RELEASES.md`, `docs/` | Product + architecture reference |

### E. Mutable state (`bot/data/` volume)

`config.json`, `moneypenny.db`, **`doctrine/`** (runtime RAG corpus), `economy-cache/`, logs, avatars, `bumpers/`.
Mounted at `/app/data` inside the container (writable by uid 1000 on Docker or `0:0` mapped user under rootless Podman).

**Hard rule:** never commit real doctrine / RAG corpus into the public repo.
Runtime corpus = `bot/data/doctrine/` (gitignored). Public git only has product
docs + `docs/examples/doctrine/*.example.md` templates. Top-level `/doctrine/`
is gitignored.

### Topological seams (where clean cuts go)

- **Provider boundary:** `crates/mp-music/` — platforms are `local | youtube | stream` only
- **Router boundary:** `crates/mp-control/` + `crates/mp-http/src/command.rs` — all chat, web, voice, and LLM tool calls exit through here
- **HTTP boundary:** `crates/mp-http/` — every external HTTP input, auth check, CSRF check, and upload validation enters here
- **RAG ingest boundary:** `crates/mp-rag/src/doctrine.rs` — one path for all doctrine sources
- **Sidecar boundary:** HTTP env URLs — bot never embeds STT/LLM/vector-DB logic in-process

---

## 1. No test-passing architecture

- **Only clean cuts** along the seams above.
- **Deleting the old structure is part of the same task** as creating the new one. Do not leave parallel code paths, feature flags for the old world, or "temporary" adapters that exist only to green tests.
- Forbidden patterns: wrapper that delegates to old + new; `if (legacy)` branches; duplicate handlers; stub modules that fake success without owning the real behavior.

---

## 2. Work may cascade

If the task ends with **red tests**, pull in **directly affected** code up the ownership tree until **all tests are green**. Do not stop at a partial fix that leaves the suite broken or the seam dishonest.

---

## 3. Fix at the highest responsible owner

- Start **local** to the symptom (the failing test, file, or function).
- If the root cause is not there, **move up one ownership level** until you find the module that should enforce the invariant.
- **Do not** patch callers to compensate for a broken owner. **Do not** add middleware-level workarounds for provider bugs.

Examples:
- Bad playback URL → fix `mp-music` (`url_guard.rs` / provider), not `player_api.rs` string hacks
- Rights bypass → fix `mp-rights` + `mp-control` / `authz.rs`, not a one-off check in a handler
- Invalid doctrine path → fix `mp-rag` `safe_name`, not the ingest caller

---

## 4. Known bad patterns (append when discovered)

When you hit a failure mode — especially one an LLM "fixed" wrong — add a **one-line entry** here so future sessions avoid it.

<!-- Format: `- [YYYY-MM-DD] <pattern> → <correct owner/fix>` -->

- [2026-06-20] Listing a channel's files via full-client `ftgetfilelist` silently returns empty and TS6 WebQuery returns `5120 out-of-scope`. → Co-located deploy bind-mounts the TS `files/` tree (`TS6_FILES_DIR`, `crates/moneypenny/src/file_drop.rs`) and scans `virtualserver_<sid>/channel_<cid>/` on disk with symlink containment.
- [2026-06-20] Web Player API calling executor directly bypasses rank gating that TS chat and voice use. → Route HTTP commands through `deny_unless_async` + `dispatch_command` in `mp-http`.
- [2026-06-20] `\uXXXX` CJK escapes in source bypass naive regexes and render non-English text at runtime. → `crates/moneypenny/tests/english_only.rs` decodes `\uXXXX` and `\u{XXXX}` escapes before scanning.
- [2026-06-20] `.env` `MUSIC_DIR=./music` passed into the bot container resolves to `/app/music` on the read-only rootfs → uploads fail with `ENOENT`. → `docker-compose.yml` pins container `MUSIC_DIR=/music`; host bind uses `MUSIC_HOST_DIR` or `.env` `MUSIC_DIR` for the volume source only.
- [2026-06-20] Voice commands ("moneypenny pause/resume") fail **only while music is playing** when wake hard-pauses music (`player.pause()`), entangling pause/resume/`savedMusic`. → Use **volume duck** (`AudioPlayer::duck_for_stt()` / `restore_from_stt_duck()`, `duckMusicVolume`), settle window, and `voice_reply_clears_saved_music()` for TTS handoff.
- [2026-07-08] Skipping Opus packets ≤12 bytes as DTX drops valid encoded silence (~3 bytes) → STT never fires. → `mp-audio` decodes first, classifies DTX only after decode fails on tiny packets; uses per-speaker decoders so concurrent speakers never corrupt decoder state.
- [2026-07-08] Voice false positives (`now`/`forget`/mid-banter transport verbs, bare `play` without a title). → Guard in `mp-voice` (`voice_command_shape_ok` + bare-`play` rejection); never reintroduce STT English-word → command alias tables (`pod`→pause, etc.).
- [2026-07-08] Web↔TS rank link must be **exact** nickname match — substring matching lets low-privilege web users inherit high TS groups (`mp-http/src/authz.rs`).
- [2026-06-20] TS6 rank gating sees empty `serverGroups` on full-client chat events → everyone denied admin/`!follow`/`!vol`. → Enrich via HTTP WebQuery (`clientlist?-groups`, `clientinfo` by `invokerClid`); see `docs/rank-gating.md`.
- [2026-06-20] `!follow` returns "Failed to move" when bot is already in the invoker's channel — TS `clientMove` error 770. → Skip move when `channel_id` matches and treat error `770` as success (`mp-ts/src/query.rs` & `moneypenny/src/moves.rs`).

---

## 5. Deploy safeguards (mandatory for agents)

### x86 Server — CURRENT PRODUCTION (rootless Podman)

Live host is `allie@192.168.1.89` (`rgbmasheen`), deploy dir **`/media/storage/moneypenny`**.

```bash
./scripts/deploy-server.sh              # pull → build → recreate → verify
./scripts/deploy-server.sh --verify     # post-deploy checks only
./scripts/deploy-server.sh --services bot,stt-whisper
```

**Never drive `docker compose` by hand here.** The runtime is `podman-compose`
emulating the Docker CLI, and three of its behaviours produce a *running but
wrong* deployment — the worst failure shape, because everything looks healthy:

| Trap | Consequence | Handled by |
|------|-------------|------------|
| `COMPOSE_FILE` in `.env` is **not honoured** | A bare `docker compose up -d` drops `docker-compose.rootless-fix.yml`; the bot returns on bridge networking with `BIND_ADDRESS=0.0.0.0`, publishing the admin UI on every LAN interface | script always passes all three `-f` flags, overlay last |
| `up` **restarts** an existing stopped container instead of recreating it | Environment changes appear to deploy while the old env stays live | script runs `podman rm -f` first |
| `podman-compose` has **no `rm` subcommand** | `docker compose rm` exits 2 mid-deploy | script uses `podman rm -f <name>` |

Also: the remote login shell is **fish** — wrap remote commands in `bash -lc`
or `(...)` is parsed as command substitution. And `user: "0:0"` in the overlay
is **correct, not a privilege bug**: under rootless Podman container-uid-0 maps
to the host user that owns the bind mounts, while uid 1000 lands in an unowned
subuid range.

---

## Before completing any task

Run these checks **yourself** (do not tell the user to run them):

1. **Secrets** — scan the diff and touched files for hardcoded API keys, passwords, tokens, private keys
2. **Injection** — SQL (parameterized `rusqlite::params!` only), shell (no shell interpolation with user input), path traversal (`LocalProvider` / `DoctrineStore` / `file_drop` canonical containment), SSRF (`url_guard`)
3. **Input validation** — every new/changed HTTP body, query param, and upload validated in `mp-http`; TS chat commands parsed via `mp-control`
4. **Rust clippy & tests** — `cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings && cargo test --locked --manifest-path crates/Cargo.toml --workspace`
5. **Web lint, tests, build** (when `bot/web/` changes) — in `bot/web/`: `npm run lint && npm test && npm run build && npm audit --audit-level=moderate`
6. **Sidecars & compose** (when `services/` or compose files change) — `python3 -m py_compile services/*/*.py` and `docker compose -f docker-compose.yml -f docker-compose.server.yml config --quiet`

Task is **not done** until these pass (or you explicitly report a blocked external dependency).

## Test commands

```bash
cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path crates/Cargo.toml --workspace
(cd bot/web && npm run lint && npm test && npm run build && npm audit --audit-level=moderate)
python3 -m py_compile services/*/*.py
bash -n install.sh scripts/*.sh
./scripts/ci-validate.sh              # Rust clippy+tests, Vue lint/test/build, sidecars, compose
./scripts/phase0-validate.sh --check-only
```

---

## Project conventions

- **Music platforms:** `local`, `youtube`, `stream` only — no CN providers
- **LLM/RAG/voice/roast:** gated in `config.json`; hot-reload via Settings API where implemented
- **RAG substrate** (TurboVec, embedding URL): may require bot restart + `--profile rag`
- **Commits:** complete sentences; focused diffs; every changed line traces to the request
- **Docs:** do not add markdown files the user did not ask for; update existing docs when behavior changes

---

## Behavioral guidelines

### Think before coding

- State assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — do not pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what is confusing. Ask.

### Simplicity first

- Minimum code that solves the problem. Nothing speculative.
- No features, abstractions, or configurability beyond what was asked.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

### Surgical changes

- Do not "improve" adjacent code, comments, or formatting.
- Do not refactor unrelated broken code unless asked.
- Match existing style.
- Remove orphans **your** changes created; mention pre-existing dead code, do not delete it unless asked.
- Every changed line should trace to the user's request.

### Goal-driven execution

- Transform tasks into verifiable goals with explicit checks.
- Multi-step work: brief plan with `step → verify:` per step.
- Prefer: reproduce with test → fix → green suite.

**Working if:** smaller diffs, fewer rewrites, questions before mistakes not after.