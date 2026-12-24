# Moneypenny v2 — Roadmap & Evolution

Moneypenny v2 replaces both the legacy TypeScript bot (`archive/node-bot-final`) and monolithic Rust+Vue stack (`archive/rust-v1`) with a clean two-process Linux server architecture (`moneypenny-media` in Rust + `moneypenny-app` in Python 3.12+ via `uv`).

---

## Shipped Capabilities (v2.0)

- **Real-Time Media & Mixing (`media/`):**
  - Native TeamSpeak 6 UDP transport (`tsclient-rs`) + HTTP WebQuery with numeric SGID->group-name expansion.
  - Per-speaker `libopus` RX decoder pool (`HashMap<i32, SpeakerState>`) eliminating multi-speaker state corruption.
  - Master 2-bus 48 kHz stereo PCM mixer: dual-deck 2-second cosine Bus A crossfades, EBU R128 `loudnorm`, smooth 120 ms voice ducking, Bus B arbitrary-rate resampler, soft-clip limiter, Ogg/Opus Icecast publisher, and live browser `MixPcm` (`0x05`) tee.
  - Priority-separated UDS IPC (`ctrl_tx` vs. lossy `voice_tx`) + fail-open emergency transport commands (`!stop`, `!pause`, `!resume`, `!vol`) when Python restarts.
- **Voice Orchestration (`app/src/moneypenny/voice.py`):**
  - `CascadedVoiceEngine`: 512-sample buffered ONNX Silero VAD -> resident Vulkan `whisper-server` (`ggml-large-v3-turbo.bin`) -> SSE sentence-streamed resident `PiperVoice` (~450 ms time-to-first-audio).
  - `DuplexVoiceEngine`: Zero-dependency RFC 6455 WebSocket full-duplex S2S engine with `<200 ms` barge-in (`flush_voice`) and `BrainDisposer` tool bridging.
- **Rank-Gated Doctrine, Memory & Ops Scribe (`rag.py`, `db/`, `ops.py`):**
  - Single-SQLite `FTS5` BM25 + `Float16VectorCache` dense cosine Reciprocal Rank Fusion (`BAAI/bge-large-en-v1.5` + optional `/rerank`), SQL-filtered by clearance before scoring, with temporal validity (`valid_from` / `valid_until`) and `!forget`.
  - Linux `inotify` watcher on `TS6_FILES_DIR` ingesting Markdown doctrine, `Ship_List.md`, audio drops, and Star Citizen terminal screenshots.
  - `OpsScribe` (`!op start` / `!op note` / `!op end`): passive zero-extra-GPU Whisper comms log -> structured Markdown AAR in `doctrine/aars/` + Pandoc/Typst PDF export.
- **Star Citizen Economy, Vision OCR & Wing Planner (`economy.py`):**
  - 38-ore catalog & 6 refinery yield calculators (`!mine`, `!refine`, `!workorder`).
  - Multimodal Vision OCR Terminal Pricer (`economy_terminal_snapshots`) feeding `!trade` ahead of cached UEX/seed lookups.
  - `!crew <mission>` Wing Composition Planner matching live TeamSpeak pilots against `Ship_List.md` hangars.
- **Live TeamSpeak Presence & Operator Console (`ops.py`, `web/`, `mcp_server.py`):**
  - `TsHudSynchronizer` updating bot client description and optional HUD channel topic/description; `auto_follow`, `idle_channel`, `empty_channel_stop_sec`, and live `bot_nickname` sync.
  - Multi-channel / whisper-target ops dispatch (`!whisper channel|client|group|all|clear`, `!broadcast`, `!op broadcast`) preserving the single-bot architecture.
  - Zero-Node FastAPI + Jinja2 + vendored HTMX/SSE/Alpine Console (`127.0.0.1:3000`) with `/api/audio/stream` live browser audio monitor, `/history` + LRCLIB lyrics, `/harness` dry-run AI/RAG tester, YouTube search/save, track tag editor, radio profile presets, blacklist unblock, work order completion/clearing, admin password reset, and full hot-reload settings/rights editors.
  - 37-tool `/mcp` JSON-RPC 2.0 endpoint with constant-time Bearer auth (`initialize`, `ping`, `notifications/*`, `tools/list`, `tools/call`).
- **Local Full-Duplex S2S Server & Scheduled Patch Diffing (`duplex_server.py`, `economy.py`, `deploy/`):**
  - Built-in RFC 6455 `DuplexServer` (`moneypenny serve-duplex`, `moneypenny-duplex.service`, and `duplex-s2s.container` Quadlet on `renderD129`) speaking `DuplexVoiceEngine`'s protocol with `<200 ms` barge-in.
  - Scheduled `EconomyService.run_patch_diff` (`!patchdiff`) tracking commodity & fleet ship baselines in `economy_patch_baselines` and recording temporal `PatchDiff:*` KG facts, plus `lookup_trade_routes` (`!trade routes`) with offline snapshot fallback.
- **Music & Radio Depth (`music.py`, `radio.py`, `roast.py`):**
  - Embedded BPM/key seeding, `yt_saved/` offline YouTube cache (`!saveyt`), Spotify OAuth2 track/album/playlist resolution, full in-process Tidal HiFi parity (`TidalSessionManager`, `0600` `.tidal-session.json` rotating refresh tokens, `!tidal`, `moneypenny tidal-login`, JIT FLAC stream resolution, album/playlist/mix expansion), full queue modes (`seq`/`loop`/`random`/`rloop`, `!playnext`, `!jump`, `!prev`, `!remove`, `!clear`, `!vote`, `!karaoke`, `!album`, `!artist`), radio profiles (`ops`, `mining`, `combat`, `chill`), audio jingle bumpers (`bumper=1`), YouTube seed ratio, and scored roast quotes with `roast_meta` counters.

---

## Out of Scope / Excluded Legacy v1 Integrations

Legacy v1-only integrations (`sc-craft.tools` BOM expansion, `!ops` org bridge, `!mute`, poke rate limiting, ACE-Step `!generate`, MemPalace bridge, Recordings, Handset pairing, and multi-bot management) are intentionally excluded from v2.
