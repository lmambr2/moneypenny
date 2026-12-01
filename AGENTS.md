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

**Target architecture (x86_64 Linux Server, AMD GPU e.g. R9700 on `rgbmasheen`):**
Two hardened user `systemd` processes communicating over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/moneypenny/media.sock`, `0600`), plus host GPU inference (`Ollama` / `llama-server`) and one Podman Quadlet (`whisper-server`). Single-bot architecture.

### A. Real-Time Media Appliance (Rust — `media/`, ~5.5k LOC)
Binary: `moneypenny-media`. Owns everything with real-time 20 ms pacing or native TeamSpeak 6 UDP transport:
- **`ts/`**: Vendored `tsclient-rs`, reconnect backoff supervisor, chat chunking (≤750 chars), HTTP WebQuery (`clientlist?-groups`, `770` already-in-channel move success, cooldown).
- **`audio/`**: `NativeOpus` (libopus, decode-before-DTX rule), per-speaker RX decoder pool (`HashMap<i32, SpeakerState>` — fixes v1 concurrent-speaker decode corruption), 48k→16k downsampler, Bus B arbitrary-rate resampler, real **2-bus 48 kHz stereo PCM mixer** (Bus A music w/ 120 ms smooth cosine duck ramp + Bus B TTS/bumper/duplex PCM w/ instant barge-in flush → soft-clip limiter → single Opus encoder + Icecast PCM tee).
- **`player/`**: `ffmpeg` feeder into Bus A, SSRF `url_guard`, canonical path containment for local files.
- **`fallback.rs`**: Fail-open emergency `!stop` / `!pause` / `!resume` / `!vol` if `moneypenny-app` is restarting.
- **`ipc.rs`**: Length-prefixed binary + JSON framing over UDS (`0x01` Control JSON, `0x02` RX 16 kHz Voice PCM, `0x03` TX Voice PCM, `0x04` TX Voice End).

### B. Application Server & Operator Console (Python 3.12+ via `uv` — `app/`)
Package: `moneypenny`. Owns all control, AI, RAG, voice orchestration, economy, radio, MCP, SQLite, and the zero-Node Operator Console:
- **`config.py`**: **Strict split** — `Secrets` read *only* from `systemd` `EnvironmentFile`/`LoadCredential` (never stored in SQLite or returned over HTTP); `AppSettings` stored in a typed, versioned SQLite `settings` table with hot-reload. No `config.json`.
- **`db/`**: Single SQLite DB (`moneypenny.db`, WAL + FK, zero dynamic SQL f-strings — `json_each(?)` for IN filters) storing auth (Argon2id + transparent bcrypt upgrade from v1), music/playlists/ratings/blacklist, **hybrid `FTS5` BM25 + dense cosine RRF** for Doctrine RAG, User Memory, and Temporal KG, Hangars/Work Orders/Economy cache, Roast, and `migrate_v1.py`.
- **`rights.py` & `control.py`**: Default-deny rank gating (`guest < member < dj < analyst < admin`), **exact** Web↔TS nickname linking (never substring), deterministic `!command` parser (`"never put the model between a user and skip"`), and `BrainDisposer`.
- **`music.py` & `radio.py`**: Local library scanner (canonical containment + `mutagen`), YouTube (`yt-dlp` without shell), HTTP streams (SSRF check), in-process Tidal/Spotify resolvers, LRCLIB lyrics, Camelot harmonic Radio Director + Bus B bumpers.
- **`voice.py`**: Pluggable `VoiceEngine` protocol: `CascadedVoiceEngine` (in-process ONNX Silero VAD + resident GPU `whisper-server` HTTP client + resident in-process `PiperVoice` CPU TTS streaming raw PCM to Rust Bus B, ~30 ms latency, zero subprocesses) + `DuplexVoiceEngine` drop-in hook for future AMD full-duplex S2S models.
- **`brain.py` & `rag.py`**: OpenAI-compatible `/v1` client supporting both host Ollama and `llama-server` + `llama-swap` (`cache_prompt` KV prefix reuse + `/v1/embeddings` + `/rerank`), rank-filtered Doctrine store (filtered in SQL before scoring), symlink-safe `TS6_FILES_DIR` file-drop poller, Pandoc + Typst PDF/DOCX export.
- **`economy.py`, `roast.py`, `mcp_server.py`**: 38-ore catalog, 6 refinery methods, cached UEX/sc-trade/sc-wiki clients, `Ship_List.md` hangar sync, Roast with opt-out, official Python `mcp` SDK at `/mcp` (constant-time Bearer auth + `NEEDS_CONFIRMATION` policy for high-impact tools).
- **`web/`**: FastAPI + Jinja2 + vendored HTMX 2.0.4 / SSE ext / Alpine.js 3.14.8 (108 KB total, zero CDN, zero build step), loopback-bound (`127.0.0.1:3000`), admin-created local accounts, HttpOnly SameSite=Lax cookies, mandatory CSRF on all mutations.

### C. Deployment (`deploy/`)
- `deploy/systemd/moneypenny-media.service` & `moneypenny-app.service` — hardened user systemd units.
- `deploy/quadlets/whisper-server.container` & `whisper-server.Containerfile` — Podman Quadlet running `whisper-server` directly on AMD Vulkan (`renderD129` compute card only, never `renderD128`).
- `deploy/deploy-server.sh` — pull → `cargo build --release` → `uv sync --frozen --all-extras` → reload/restart systemd → post-deploy assertions (loopback bind, IPC, native Opus, TS connected, whisper healthy). Remote shell on `rgbmasheen` is `fish` — always wrap remote commands in `bash -lc`.

**Hard rule:** Never commit real doctrine / RAG corpus into the public repo. Runtime corpus lives in `data/doctrine/` (gitignored). Public repo holds only templates under `docs/examples/doctrine/*.example.md`.

---

## Known Bad Patterns (Do Not Reintroduce)

- Never run `whisper-cli` or `piper` via per-utterance `subprocess.run` — use resident `whisper-server` (Quadlet) and resident in-process `PiperVoice`.
- Never share one Opus decoder across speakers — keep `SpeakerDecoderPool` (`HashMap<i32, SpeakerState>`) in `media/src/audio/rx_pool.rs`.
- Never hard-pause music on voice wake — smoothly duck Rust Mixer Bus A (`set_duck`) and mix TTS/bumpers on Bus B.
- Never allow bare `"play"` without a title from voice STT or introduce English-word STT alias tables (`voice.py`).
- Never substring-match Web↔TS nicknames (`rights.py::link_web_user_to_ts_groups`).
- Never store secrets in SQLite or return them over HTTP (`config.py::Secrets`).
- Never bring back `podman-compose` overlays or Node/npm toolchains.

---

## Before Completing Any Task

Run `./scripts/ci-validate.sh` (which runs `cargo clippy -D warnings`, `cargo test`, `cargo build`, `ruff check`, `pytest` including live Rust↔Python UDS IPC & English-only policy, and `bash -n`). Also verify zero hardcoded secrets, strictly parameterized SQL (no f-string SQL), canonical path containment, and SSRF validation.