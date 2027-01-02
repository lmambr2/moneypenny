# Moneypenny v2

**Colonel Moneypenny** — a local-first TeamSpeak 6 music deck, autonomous harmonic radio DJ, rank-gated org doctrine AI assistant, live Ops Scribe (automated PDF AARs), Star Citizen economy/OCR/wing quartermaster, voice assistant, and zero-Node operator console built for x86_64 Linux servers with AMD GPUs.

> Legacy releases are preserved permanently at git tags [`archive/rust-v1`](https://github.com/lmambr2/moneypenny/tree/archive/rust-v1) (monolithic Rust + Vue SPA) and [`archive/node-bot-final`](https://github.com/lmambr2/moneypenny/tree/archive/node-bot-final) (TypeScript).

---

## Architecture at a Glance

Moneypenny v2 uses **strictly two languages/toolchains (Rust + Python via `uv`)**, **zero Node/TypeScript/npm**, **zero `podman-compose`**, and a **single SQLite database**:

| Component | Location | Responsibility |
|-----------|----------|----------------|
| **`moneypenny-media`** | [`media/`](media/) (Rust) | Native TeamSpeak 6 client (`tsclient-rs`), HTTP WebQuery (`/1/servergrouplist` SGID expansion + Live HUD), per-speaker Opus decoding, real **2-bus 48 kHz stereo PCM mixer** (dual-deck 2 s cosine crossfades + EBU R128 `loudnorm` + 120 ms smooth ducking + Bus B TTS/bumper/duplex mixing + Icecast publisher + live browser PCM tee), `yt-dlp -> ffmpeg` streaming, SSRF `url_guard`, fail-open emergency `!stop`/`!pause`, and priority-split UDS IPC. |
| **`moneypenny-app`** | [`app/`](app/) (Python 3.12+ / `uv` / FastAPI) | Deterministic command router (`!play`, `!playnext`, `!mode`, `!playlist`, `!tags`, `!saveyt`, `!tidal`, `!ask`, `!analyst`, `!op`, `!whisper`, `!broadcast`, `!refine`, `!trade routes`, `!ships specs`, `!crew`, `!patchdiff`, `!valheim-mods`, `!radio`, `!remember`, `!forget`, `!kg`, `!roast`, TS ops), `BrainDisposer` OpenAI tool-calling, default-deny rank gating, single-SQLite `FTS5` + `Float16VectorCache` RRF hybrid RAG/memory, 512-sample ONNX Silero VAD + streaming `PiperVoice` TTS + WebSocket `DuplexVoiceEngine` + built-in `serve-duplex` S2S server, Vision OCR Terminal Pricer, Pandoc/Typst PDF export, read-only Valheim BepInEx mod inspector, 37-tool `/mcp` server, and zero-build **Jinja2 + HTMX/SSE + Alpine.js** Operator Console (`/history`, `/harness`, live `/api/audio/stream`). |
| **GPU Inference** | Host + [`deploy/`](deploy/) | Host `Ollama` (ROCm) or `llama-server` + `llama-swap` (`num_ctx=65536`, `cache_prompt`, `BAAI/bge-large-en-v1.5` embeddings, `/rerank`, vision OCR), plus resident STT (`whisper.cpp` `/inference` via native `moneypenny-whisper.service`, Docker/Podman container, or any OpenAI `/v1/audio/transcriptions` server). |

Operator Guides:
- [GPU Inference & Workstation Deployment](docs/deploy-amd.md)
- [TeamSpeak 6 Permissions, Rights & Live HUD](docs/teamspeak-and-rights.md)
- [Doctrine RAG, Ops Scribe & Voice Pipeline](docs/rag-and-voice.md)
- [Star Citizen Economy, Vision OCR, Wing Planner & MCP](docs/economy-and-mcp.md)

---

## Quick Start (Local Development)

Prerequisites: Rust toolchain + `libopus-dev` + `pkg-config` + `ffmpeg`, and Python 3.12+ with [`uv`](https://docs.astral.sh/uv/).

```bash
# Run full lint, unit tests, live Rust <-> Python UDS IPC test, and shell validation:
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

```bash
uv run --project app moneypenny migrate-v1 \
  --from-db /path/to/old/bot/data/moneypenny.db \
  --from-config /path/to/old/bot/data/config.json \
  --to-db /media/storage/moneypenny/data/moneypenny.db
```

---

## Workstation Deploy (`bigboi` — User `systemd`)

1. Copy [`deploy/systemd/moneypenny.env.example`](deploy/systemd/moneypenny.env.example) to `~/.config/moneypenny/secrets.env` (`chmod 0600`) and populate secrets (`TS6_*`, optional `LLM_API_KEY`, `STT_API_KEY`, `UEX_API_KEY`, `MCP_TOKEN`).
2. Download voice weights (`./scripts/download-whisper-ggml.sh`, `./scripts/download-piper-voice.sh`, `./scripts/download-silero-vad.sh`) or point `voice.whisper_url` at any OpenAI `/v1` or `whisper.cpp` STT endpoint.
3. Deploy and verify locally on `bigboi` (existing `~/.config/systemd/user/*.service` files and drop-ins are preserved unless `--install-units` is passed):

```bash
./deploy/deploy-server.sh                    # pull -> build -> sync -> restart media + app -> verify
./deploy/deploy-server.sh --app-only         # skip Rust build & restart moneypenny-app only
./deploy/deploy-server.sh --with-native-stt  # also build & install native moneypenny-whisper.service
./deploy/deploy-server.sh --verify           # post-deploy health, loopback, IPC, Opus, TS & STT checks
```

---

## License

MIT — see [LICENSE](LICENSE).
