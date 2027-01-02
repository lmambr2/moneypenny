# Moneypenny v2 — Agent Steering

This file guides AI coding assistants working in this repo. Follow it unless the user overrides it for a specific task.

**Branches & archives:**
- `master` is the default branch; legacy Node v0 is archived at tag `archive/node-bot-final` and monolithic Rust v1 is archived at tag `archive/rust-v1`.

**Language policy:** English-only source (`media/src/`, `app/src/`). No Chinese platforms, APIs, or user-facing strings. Runtime data (song titles, etc.) may be any language. Enforced by `app/tests/test_web_console.py::test_english_only_source_policy` (including `\uXXXX` escape decoding).

**Toolchains (strictly 2 — zero Node/TypeScript/npm):**
- **Rust (`media/`):** `cargo clippy --manifest-path media/Cargo.toml --all-targets -- -D warnings && cargo test --manifest-path media/Cargo.toml`
- **Python (`app/` via `uv`):** `uv run --project app ruff check app/src app/tests && uv run --project app pytest -v app/tests`

---

## 0. System Map

Fix bugs at the **owner** layer, not in a shim one level down.

**Target architecture (x86_64 Linux Workstation `bigboi`, AMD GPU):**
Two hardened user `systemd` processes communicating over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/moneypenny/media.sock`, `0600`), plus host GPU inference (`Ollama` / `llama-server`) and decoupled resident STT (native `moneypenny-whisper.service`, Docker/Podman container, or any OpenAI `/v1/audio/transcriptions` endpoint). Single-bot architecture.

### A. Real-Time Media Appliance (Rust — `media/`)
Binary: `moneypenny-media`. Owns everything with real-time 20 ms pacing or native TeamSpeak 6 UDP transport:
- **`ts/`**: Vendored `tsclient-rs`, reconnect backoff supervisor, chat chunking (<=750 chars), HTTP WebQuery (`/1/servergrouplist` numeric SGID->name expansion, `clientlist?-groups`, `770` already-in-channel move success, Live HUD `clientedit`/`channeledit`, cooldown).
- **`audio/`**: `NativeOpus` (libopus, decode-before-DTX rule), per-speaker RX decoder pool (`HashMap<i32, SpeakerState>`), 48k->16k downsampler, Bus B arbitrary-rate resampler, real **2-bus 48 kHz stereo PCM mixer** (Bus A dual-deck 2 s cosine crossfade + 120 ms smooth cosine duck ramp + instant pause gating; Bus B TTS/bumper PCM w/ instant barge-in flush -> soft-clip limiter -> single Opus encoder + broadcast PCM tee).
- **`player/`**: `ffmpeg` feeder (with `yt-dlp -> ffmpeg` non-expiring YouTube pipe + EBU R128 `loudnorm`) into Bus A, supervised Icecast Ogg/Opus publisher, SSRF `url_guard`, canonical path containment for local files.
- **`fallback.rs`**: Fail-open emergency `!stop` / `!pause` / `!resume` / `!vol` if `moneypenny-app` is restarting.
- **`ipc.rs`**: Length-prefixed binary + JSON framing over UDS with split priority control queue vs. lossy voice queue (`0x01` Control JSON, `0x02` RX 16 kHz Voice PCM, `0x03` TX Voice PCM, `0x04` TX Voice End, `0x05` 48 kHz Stereo Mix PCM Tee).

### B. Application Server & Operator Console (Python 3.12+ via `uv` — `app/`)
Package: `moneypenny`. Owns all control, AI, RAG, voice orchestration, ops scribing, economy, radio, MCP, SQLite, and the zero-Node Operator Console:
- **`config.py`**: **Strict split** — `Secrets` read *only* from `systemd` `EnvironmentFile`/`LoadCredential` (never stored in SQLite or returned over HTTP); `AppSettings` stored in a typed, versioned SQLite `settings` table with hot-reload. No `config.json`.
- **`db/`**: Single SQLite DB (`moneypenny.db`, WAL + FK, zero dynamic SQL f-strings — `json_each(?)` for IN filters) storing auth (Argon2id + transparent bcrypt upgrade from v1), music/playlists/ratings/blacklist, **hybrid `FTS5` BM25 + `Float16VectorCache` dense cosine RRF** with temporal validity (`valid_from` / `valid_until`) for Doctrine RAG, User Memory, and Temporal KG, Hangars/Work Orders/Terminal OCR Snapshots/Economy cache, Roast, and `migrate_v1.py`.
- **`rights.py`, `control.py` & `skills.py`**: Default-deny rank gating (`guest < member < dj < analyst < admin`), **exact** Web<->TS nickname linking (never substring), deterministic `!command` parser (`"never put the model between a user and skip"`), `BrainDisposer` OpenAI `tools` loop, and `{data_dir}/skills/*.md` Operator Skills (`!<skill-name>`, `!skills [list|show|reload]`, frontmatter `name`/`aliases`/`min_role`/`tools`/`maxSteps`/`analyst`, canonical path containment, built-in shadowing guard).
- **`music.py` & `radio.py`**: Local library scanner (canonical containment + `mutagen`), YouTube (`yt-dlp` canonical watch URLs), HTTP streams (async DNS + `allow_lan_streams` SSRF check), non-blocking `tidalapi`/Spotify resolvers, word-boundary `blocked_genres` enforcement, LRCLIB lyrics, contextual LLM + Camelot harmonic Radio Director + Bus B bumpers + Icecast output.
- **`voice.py`**: `CascadedVoiceEngine` only. 512-sample buffered ONNX Silero VAD (64-sample context) + dual-protocol `WhisperServerClient` supporting `whisper.cpp` `/inference` and OpenAI `/v1/audio/transcriptions` + SSE sentence-streamed resident `PiperVoice` CPU TTS to Bus B, zero subprocesses, operator-defined `user_aliases`. Every utterance is Whisper, then `BrainDisposer`, then TTS. Cascaded playback does not barge in.
- **`brain.py`, `rag.py` & `ops.py`**: OpenAI-compatible `/v1` client (`Ollama` + `llama-server`, `num_ctx`, `cache_prompt`, SSE streaming, multi-round `chat_with_tools`, multimodal `vision_extract_json`, `BAAI/bge-large-en-v1.5` embeddings, `/rerank`), rank-filtered Doctrine store, Linux `inotify` `TS6_FILES_DIR` watcher, `OpsScribe` (`!op start/note/end` -> Typst PDF AARs), `TsHudSynchronizer`, and `auto_follow`/`idle_channel` presence autopilot.
- **`economy.py`, `roast.py`, `valheim.py`, `mcp_server.py`**: 38-ore catalog, 6 refinery methods, Vision OCR Terminal Pricer (`economy_terminal_snapshots`), `!crew` Wing Planner, `Ship_List.md` hangar sync, Roast with per-user quote pruning + opt-out, read-only Valheim dedicated server BepInEx inspector (`!valheim-mods` / `!vmods` + ECMA-335/PE/log inspection + Strata tool calling), and 30-tool `/mcp` endpoint (constant-time Bearer auth + `NEEDS_CONFIRMATION` strictly on `kick`/`moveall`/`blacklist`).
- **`web/`**: FastAPI + Jinja2 + vendored HTMX 2.0.4 / SSE ext / Alpine.js 3.14.8 (108 KB total, zero CDN, zero build step), loopback-bound (`127.0.0.1:3000`), live `/api/audio/stream` browser monitor, file uploads, and full settings/rights editors.

### C. Deployment (`deploy/`)
- `deploy/systemd/moneypenny-media.service`, `moneypenny-app.service`, & optional `moneypenny-whisper.service` — hardened user systemd units (`*.service.d/override.conf` for host-specific mounts/ordering).
- `scripts/build-whisper-server.sh` — portable native `whisper-server` builder (auto-detects CUDA, Vulkan, or CPU).
- `deploy/quadlets/whisper-server.container` & `whisper-server.Containerfile` — opt-in container / Podman Quadlet STT recipe (`GroupAdd=keep-groups`, no `:Z`, `renderD129` compute card only on dual-GPU AMD hosts).
- `deploy/deploy-server.sh` — deploys `moneypenny-media` + `moneypenny-app` locally on `bigboi` (or optional `DEPLOY_HOST` via SSH) while preserving existing `~/.config/systemd/user/*.service` units (`--install-units` to overwrite, `--app-only`, `--with-native-stt`, `--with-quadlet-stt`).

**Hard rule:** Never commit real doctrine / RAG corpus or live operator skills into the public repo. Runtime corpus and skills live in `data/doctrine/` and `data/skills/` (gitignored). Public repo holds only templates under `docs/examples/doctrine/*.example.md` and `docs/examples/skills/*.example.md`.

---

## Known Bad Patterns (Do Not Reintroduce)

- Never run `whisper-cli` or `piper` via per-utterance `subprocess.run` — use resident `whisper-server` (native `moneypenny-whisper.service`, Docker/Podman, or OpenAI `/v1/audio/transcriptions`) and resident in-process `PiperVoice`.
- Never share one Opus decoder across speakers — keep `SpeakerDecoderPool` (`HashMap<i32, SpeakerState>`) in `media/src/audio/rx_pool.rs`.
- Never hard-pause music on voice wake — smoothly duck Rust Mixer Bus A (`set_duck`) and mix TTS/bumpers on Bus B.
- Never allow bare `"play"` without a title from voice STT or hardcode English-word STT alias tables in source (`voice.py`; only operator-configured `voice.user_aliases` are permitted).
- Never substring-match Web<->TS nicknames (`rights.py::link_web_user_to_ts_groups`).
- Never store secrets in SQLite or return them over HTTP (`config.py::Secrets`).
- Never bring back `podman-compose` overlays or Node/npm toolchains.
- Never bring back `DuplexVoiceEngine`, `serve-duplex`, or a second full-duplex speech model. Voice stays `Whisper -> BrainDisposer -> TTS`.

---

## Before Completing Any Task

Run `./scripts/ci-validate.sh` (which runs `cargo clippy -D warnings`, `cargo test`, `cargo build`, `ruff check`, `pytest` including live Rust<->Python UDS IPC & English-only policy, and `bash -n`). Also verify zero hardcoded secrets, strictly parameterized SQL (no f-string SQL), canonical path containment, and SSRF validation.
