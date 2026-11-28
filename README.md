<p align="center">
  <img src="./assets/wordmark.svg" alt="Moneypenny" width="620">
</p>

<p align="center">
  A self-hosted <b>AI + music assistant</b> for a <b>TeamSpeak 6</b> server.<br>
  <b>Rust bot binary + Vue 3 SPA + local HTTP sidecars</b> for x86_64 Linux servers.<br>
  <br>
  <b>No cloud required.</b> Whisper STT · Piper British TTS · local Gemma.
</p>

## Table of Contents

- [Architecture & Status](#architecture--status)
- [Features](#features)
- [Commands](#commands)
- [Quick Start](#quick-start)
- [Accessing the Web UI from Another Machine](#accessing-the-web-ui-from-another-machine)
- [Configuration Guide](#configuration-guide)
- [Deploying to Production](#deploying-to-production)
- [Documentation](#documentation)

## Architecture & Status

Moneypenny runs as a single **Rust** bot process ([`crates/`](./crates/)) serving a
**Vue 3** web admin UI ([`bot/web/`](./bot/web/)) alongside optional local HTTP
sidecars ([`services/`](./services/)).

- **Bot runtime:** Rust (`crates/moneypenny`, Axum HTTP + WebSocket, `rusqlite`, `libopus`, native TS6 `tsclient-rs`)
- **Primary target:** x86_64 Linux server (**AMD** GPU ROCm/Vulkan preferred; CPU supported)
- **Chat LLM:** Host or containerized Ollama running Gemma 4 **12B** QAT (optional **31B** analyst delegate)
- **Voice:** `whisper.cpp` (Vulkan / CPU) + Piper British TTS (`en_GB-cori-medium`)
- **Legacy Node bot:** Archived at git tag `archive/node-bot-final` and removed from the active tree. See [docs/rust-rewrite.md](./docs/rust-rewrite.md).

```bash
# Run Rust checks + tests
cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path crates/Cargo.toml --workspace

# Run Vue 3 SPA checks + build
(cd bot/web && npm run lint && npm test && npm run build)
```

## Features

**Music sources**
- **Local library** (primary) — indexed `MUSIC_DIR`; search by title/artist/album, M3U playlists, web upload, background ID3 tag enrichment.
- **Genre policy** — configurable blocked genres in Settings (clear the list to allow all).
- **YouTube** — search + direct URLs (`yt-dlp`). Optional **save-to-library**: played videos download as tagged MP3s into your local library (deduped by video ID).
- **X / Twitter / Bandcamp** — play audio directly via `yt-dlp`.
- **Spotify / Tidal** — links resolve and play via Local/YouTube or optional HiFi stream bridges (`STREAM_BRIDGE_URL`, [docs/stream-bridges.md](./docs/stream-bridges.md)).
- **Direct streams** — any public `http(s)` / Icecast URL (SSRF-guarded with DNS & redirect checks).

**AI — entirely local, no cloud**
- `!ask <question>` — fast Gemma answers with rolling per-channel/DM conversation context (4-hour inactivity TTL; clear anytime with `!newchat`, `!reset`, or `!ask --fresh <q>`); fuzzy natural-language requests drive music via tool-calls.
- `!analyst <task>` / `!agent <task>` — route heavy analysis to an optional second model (e.g. Gemma 4 31B); same doctrine grounding as `!ask`. See **[docs/remote-llm.md](./docs/remote-llm.md)**.
- **Document RAG / knowledge base** — load `.md` doctrine via the web UI (Library → Doctrine), a `git push` mirror, or dragging files into a TeamSpeak `moneypenny-drop` channel (`.md` → knowledge base, audio → music library). Grounded answers carry a `📎 Sources:` footer and enforce frontmatter `classification:` rank gates. → **[docs/rag-ingestion.md](./docs/rag-ingestion.md)**
- **Per-user memory** — `!remember <fact>` / `!recall` / `!forget`; woven into `!ask`.
- **Institutional knowledge graph** — `!kg` / `!diary` for temporal org facts (roster, roles, op history); SQLite + optional MemPalace bridge.
- **Org document workflows** — `!intsum` / `!aar` templated reports via the analyst delegate; Pandoc `.docx` export from the Library.
- **Org economy** — shopping lists: `!mine` / `!refine` (38 ores, 6 refinery methods), `!craft` / `!workorder` / `!work-items` (`sc-craft`), `!trade` (`sc-trade`), `!econ prices` (UEX). Dashboard **`/economy`** (+ `/api/economy/*`). Unstable ores marked ⚠️. No scrapers. → **[docs/economy.md](./docs/economy.md)**
- **Persona** — Miss Moneypenny: dry British MI6-secretary wit (configurable system prompt).

**Community & ops**
- **Roast** — captures chat lines, AI-grades them for cringe, auto-posts a "greatest hits" reel when enough people are present; opt out + purge with `!roastout`.
- **Rank gating** — default-deny declarative rights mapped to TS server-groups; gates typed + voice + web + LLM-driven commands (no escalation via natural language); rules can be scoped to voice or chat. Verify with `GET /api/bot/rights/debug`.
- **Radio mode (autonomous DJ)** — off by default; every *N* songs (or dead air) drops a short bumper: prerecorded jingle, station ID/time check, or doctrine/org tip (LLM + Piper TTS). Seed restock mixes local library + YouTube; `!add` jumps ahead of auto-DJ fill; empty channel pauses playback until someone returns. → **[docs/radio.md](./docs/radio.md)**
- **Voice loop** — `whisper.cpp` STT (Vulkan / CPU) + **Piper** British TTS (`en_GB-cori-medium`, [docs/voice-backends.md](./docs/voice-backends.md)); volume ducking during listening; reconnect backoff; localhost-bound web UI.
- **MCP server** — optional Bearer-authenticated JSON-RPC (`POST /mcp`) + REST (`/mcp/tools*`) endpoint for agent tooling ([docs/mcp-server.md](./docs/mcp-server.md)).

All AI/community features are **off by default** — toggle them in **Settings → AI & Permissions**.

## Commands

Chat commands (default prefix `!`):

| Command | What it does |
|---|---|
| `!play <query \| url>` | **Start now** — local first, else YouTube. YT / X / Bandcamp / Spotify / Tidal / stream URLs. `-y` YouTube, `-l` local, `-s` stream. |
| `!add <query \| url>` | **Queue** (ahead of auto-DJ fill; starts if idle) |
| `!playnext` / `!pn` | **Up next** (does not cut now-playing) |
| `!skip` / `!s` / `!n` · `!next` | **Advance one** track only |
| `!jump` / `!go <query \| url>` | **Start this now** (queue match or search/URL) |
| `!prev` `!pause` `!resume` `!stop` | Transport |
| `!queue` / `!list` · `!now` · `!clear` · `!remove <n>` · `!vol` · `!mode` | Queue / playback control |
| `!playlist` `!album` `!artist` `!vote` | Library / voting |
| `!ask [--fresh] <question>` | Ask the fast AI (4 h rolling context, grounded in doctrine + memory) |
| `!newchat` / `!reset` | Clear the active AI conversation context |
| `!analyst <task>` · `!agent <task>` | Heavy analysis (async ack + posted result; admin/`@analyst` by default) |
| `!remember <fact>` · `!recall` · `!forget` | Per-user memory |
| `!roast` · `!roastout` · `!roastin` | Show the roast reel · opt out + purge · opt back in |
| `!radio [on\|off\|status]` | Autonomous DJ — bumpers between tracks ([docs](docs/radio.md)); `on/off` admin |
| `!radio ops` · `bumper` · `say` · `prewarm` · `skipbumper` · `pin` | Station programming (`@dj` + admin) |
| `!selecttracks <json>` | Tag-driven local track selection |
| `!intsum [-s] [class:<level>] <points>` · `!aar [-s] …` | Templated INTSUM / AAR generation (`-s` saves to doctrine) |
| `!mine` · `!refine` · `!craft` · `!workorder` · `!work-items` · `!trade` · `!econ` | Economy shopping lists + craft/trade/UEX — [docs/economy.md](docs/economy.md) |
| `!kg remember <fact>` · `!kg who <name> [asof:date]` · `!kg list` · `!diary intel\|logistics <fact>` | Institutional knowledge graph (analyst-gated) |
| `!rate <1-5> [song]` · `!unrate` | Star-rate the current (or a searched) track |
| `!reindex` *(admin)* | Re-embed the doctrine corpus |
| `./scripts/reembed-doctrine.sh` | Force full re-embed (optional `--wipe-index` after model change) |
| `!ingeststatus` *(admin)* | Recent TeamSpeak file-drop ingests + any errors |
| `!move` `!follow` *(admin)* | Move the bot / follow invoker |
| `!moveclient <user> <channel>` *(admin)* | Move another user to a channel (TS6 HTTP Query) |
| `!moveall <channel>` · `!moveall confirm` *(admin)* | Mass-move everyone else in the channel (30 s confirm, max 10) |
| *(voice/NL)* | "move Bond to briefing" — fast model proposes `move_client` when invoker has move rights |

## Quick Start

On an x86_64 Linux host:

```bash
git clone https://github.com/lmambr2/moneypenny.git && cd moneypenny
./install.sh --help
./install.sh              # interactive wizard (TTY)
./install.sh -y           # non-interactive defaults
# ./install.sh --llm http://127.0.0.1:11434 --with-rag --with-voice -y
```

The installer checks Docker/Compose, writes `.env` for the server stack
(`docker-compose.yml` + `docker-compose.server.yml`), and starts the selected profiles.
Then open **http://localhost:3000** and create the first admin account.

<sub>The UI binds to `127.0.0.1:3000` by default. See below for LAN/remote access.</sub>

## Accessing the Web UI from Another Machine

### Easiest (SSH tunnel)

```bash
ssh -L 3000:localhost:3000 user@<server-ip>
```

Then open **http://localhost:3000** in your browser.

### Reverse proxy (recommended for LAN / HTTPS)

Run Caddy or nginx on the server terminating TLS and forwarding to `127.0.0.1:3000`,
then set `trustProxy: true` and `publicUrl` in **Settings**. See [docs/hardening.md](./docs/hardening.md).

## Configuration Guide

Configuration lives in two places:

1. **`.env`** (startup env vars passed to Compose) — connections, paths, and secrets. See [`.env.example`](./.env.example) and [`.env.example.server`](./.env.example.server).
2. **Web UI → Settings** (`bot/data/config.json`) — runtime behavior (LLM, RAG, voice, radio, rights, roast). Most settings hot-reload on save.

Key `.env` variables:

```env
MUSIC_DIR=/path/to/your/music
TS6_HOST=your-ts6-server
TS6_PORT=9987
TS6_QUERY_HOST=your-ts6-server
TS6_QUERY_PORT=10080
TS6_API_KEY=your-ts6-http-query-key
BOT_SESSION_SECRET=long-random-secret
LLM_URL=http://ollama:11434
LLM_MODEL=hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL
```

### Common Compose Commands

```bash
# Build and start bot + server overlay
docker compose -f docker-compose.yml -f docker-compose.server.yml --profile core up -d --build

# Follow logs
docker compose -f docker-compose.yml -f docker-compose.server.yml logs -f bot

# Add optional profiles: --profile ollama --profile rag --profile voice-server --profile memory --profile stream
```

### Clean reset (for first-run issues)

```bash
docker compose -f docker-compose.yml -f docker-compose.server.yml down --remove-orphans
rm -rf bot/data/*
docker compose -f docker-compose.yml -f docker-compose.server.yml --profile core build --no-cache bot
docker compose -f docker-compose.yml -f docker-compose.server.yml --profile core up -d --force-recreate bot
```

Ensure `bot/data/` is writable by uid 1000 under Docker (`mkdir -p bot/data && sudo chown -R 1000:1000 bot/data`).

## Deploying to Production

Production runs on `rgbmasheen` under rootless Podman (`docker-compose.rootless-fix.yml`).
Always use the guarded deploy script (never hand-run `podman-compose` on the host):

```bash
./scripts/deploy-server.sh              # pull → build → recreate → verify
./scripts/deploy-server.sh --verify     # post-deploy checks only
./scripts/deploy-server.sh --services bot,stt-whisper
```

See [AGENTS.md](./AGENTS.md) §5 for rootless Podman caveats.

## Documentation

- **[docs/rust-rewrite.md](./docs/rust-rewrite.md)** — Rust architecture, crate map, cutover & deferred backlog
- **[docs/linting.md](./docs/linting.md)** — Clippy + Biome lint/format gates
- **[docs/gpu-amd.md](./docs/gpu-amd.md)** — AMD Server: host Ollama ROCm + `whisper.cpp` Vulkan
- **[docs/remote-llm.md](./docs/remote-llm.md)** — Remote/LAN LLM + opt-in 31B analyst delegate
- **[docs/voice-backends.md](./docs/voice-backends.md)** — `whisper.cpp` STT + Piper TTS
- **[docs/voice.md](./docs/voice.md)** — voice loop wiring, probes, smoke tests
- **[docs/rank-gating.md](./docs/rank-gating.md)** — TS server-group → command/doctrine permissions
- **[docs/rag-ingestion.md](./docs/rag-ingestion.md)** — knowledge base ingestion paths
- **[docs/economy.md](./docs/economy.md)** — Star Citizen economy & work-order tooling
- **[docs/mcp-server.md](./docs/mcp-server.md)** — MCP agent server contract
- **[docs/radio.md](./docs/radio.md)** — autonomous DJ / radio mode
- **[docs/r3-workflows.md](./docs/r3-workflows.md)** — INTSUM/AAR + Pandoc export
- **[docs/hardening.md](./docs/hardening.md)** — UFW + TLS reverse-proxy recipe
- **[docs/phase0.md](./docs/phase0.md)** — first-run validation against a real TS6 server
- **[RELEASES.md](./RELEASES.md)** — release tarballs and smoke checklist
- **[DESIGN.md](./DESIGN.md)** / **[ROADMAP.md](./ROADMAP.md)** — architecture and roadmap
- **[CHANGELOG.md](./CHANGELOG.md)** — notable changes

## License & Credits

Moneypenny is released under the [MIT License](./LICENSE).
See **[CONTRIBUTORS.md](./CONTRIBUTORS.md)** for authors and attributions.

## Hardware Target

- **x86_64 Linux server**, 32 GB+ RAM recommended for Gemma 4 12B QAT
- **AMD** GPU preferred (host Ollama ROCm + `whisper.cpp` Vulkan); CPU fallback supported
