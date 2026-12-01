# Moneypenny v2

**Colonel Moneypenny** — a local-first TeamSpeak 6 music deck, autonomous harmonic radio DJ, rank-gated org doctrine AI assistant, Star Citizen economy & hangar quartermaster, voice assistant, and operator console built for x86_64 Linux servers with AMD GPUs.

> Legacy releases are preserved permanently at git tags [`archive/rust-v1`](https://github.com/lmambr2/moneypenny/tree/archive/rust-v1) (monolithic Rust + Vue SPA) and [`archive/node-bot-final`](https://github.com/lmambr2/moneypenny/tree/archive/node-bot-final) (TypeScript).

---

## Architecture at a Glance

Moneypenny v2 uses **strictly two languages/toolchains (Rust + Python via `uv`)**, **zero Node/TypeScript/npm**, **zero `podman-compose`**, and a **single SQLite database**:

| Component | Location | Responsibility |
|-----------|----------|----------------|
| **`moneypenny-media`** | [`media/`](media/) (~5.5k LOC Rust) | Native TeamSpeak 6 client (`tsclient-rs`), HTTP WebQuery, per-speaker Opus decoding, real **2-bus 48 kHz stereo PCM mixer** (smooth cosine ducking + Bus B TTS/bumper/duplex mixing + Icecast tee), `ffmpeg` playback, SSRF `url_guard`, fail-open emergency `!stop`/`!pause`, and local UDS IPC. |
| **`moneypenny-app`** | [`app/`](app/) (Python 3.12+ / `uv` / FastAPI) | Deterministic command router (`!play`, `!ask`, `!analyst`, `!refine`, `!ships`, `!radio`, `!remember`, `!kg`, `!roast`, TS ops), default-deny rank gating, single-SQLite `FTS5` + dense cosine RRF hybrid RAG/memory, in-process ONNX Silero VAD + resident `PiperVoice` TTS + Full-Duplex S2S hook, Pandoc/Typst export, official `mcp` server (`/mcp`), and zero-build **Jinja2 + HTMX/SSE + Alpine.js** Operator Console. |
| **GPU Inference** | [`deploy/quadlets/`](deploy/quadlets/) + Host | Host `Ollama` (ROCm) or `llama-server` + `llama-swap` (KV-cache prefix reuse + embeddings/rerank), plus a single Podman Quadlet running resident Vulkan `whisper-server`. |

---

## Quick Start (Local Development)

Prerequisites: Rust toolchain + `libopus-dev` + `pkg-config` + `ffmpeg`, and Python 3.12+ with [`uv`](https://docs.astral.sh/uv/).

```bash
# 1. Build & test the Rust media appliance
cargo clippy --manifest-path media/Cargo.toml --all-targets -- -D warnings
cargo test --manifest-path media/Cargo.toml
cargo build --manifest-path media/Cargo.toml

# 2. Sync & test the Python application server (includes live Rust <-> Python UDS IPC test)
uv sync --project app --extra dev
uv run --project app ruff check app/src app/tests
uv run --project app pytest -v app/tests

# Or run everything in one command:
./scripts/ci-validate.sh
```

### Running Locally

```bash
# Terminal 1: start Rust media appliance
MEDIA_SOCKET_PATH=/tmp/moneypenny-media.sock \
  ./media/target/debug/moneypenny-media --data-dir ./data --music-dir ./music

# Terminal 2: start Python app + Operator Console (loopback http://127.0.0.1:3000)
MEDIA_SOCKET_PATH=/tmp/moneypenny-media.sock \
  uv run --project app moneypenny serve --host 127.0.0.1 --port 3000
```

Visit `http://127.0.0.1:3000` to complete first-run admin setup (or run `uv run --project app moneypenny create-admin --username admin`).

---

## Migrating Existing v1 Production Data

Moneypenny v2 includes a non-destructive, idempotent migration CLI that reads your v1 SQLite database read-only, copies users (automatically upgrading legacy bcrypt hashes to Argon2id on next login), play history, ratings/tags, playlists, blacklist, memories, KG facts, hangars, work orders, and roast quotes, translates non-secret settings from `config.json`, and prints a checklist of secrets to move to `secrets.env`:

```bash
uv run --project app moneypenny migrate-v1 \
  --from-db /path/to/old/bot/data/moneypenny.db \
  --from-config /path/to/old/bot/data/config.json \
  --to-db /media/storage/moneypenny/data/moneypenny.db
```

---

## Production Deploy (`rgbmasheen` — User `systemd` + Podman Quadlet)

1. Copy [`deploy/systemd/moneypenny.env.example`](deploy/systemd/moneypenny.env.example) to `~/.config/moneypenny/secrets.env` (`chmod 0600`) and populate secrets (`TS6_*`, optional `LLM_API_KEY`, `UEX_API_KEY`, `MCP_TOKEN`).
2. Deploy and verify:

```bash
./deploy/deploy-server.sh              # pull -> cargo build --release -> uv sync -> restart -> verify
./deploy/deploy-server.sh --build-stt  # also build the Vulkan whisper-server Quadlet image
./deploy/deploy-server.sh --verify     # post-deploy health, loopback, IPC, Opus, TS & STT checks
```

---

## License

MIT — see [LICENSE](LICENSE).
