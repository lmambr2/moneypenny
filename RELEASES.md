# Moneypenny v2 — Releases & Deployment Artifacts

Moneypenny v2 deploys directly from git onto `bigboi` and Linux workstations using hardened user `systemd` units plus optional native or container STT. There are zero Node/npm build steps and zero `docker-compose` / `podman-compose` overlays.

> Legacy releases remain archived permanently at git tags `archive/rust-v1` and `archive/node-bot-final`.

---

## Release Layout

| Component | Artifact / Unit | Build / Sync Command |
|-----------|-----------------|----------------------|
| **Media Appliance** | `media/target/release/moneypenny-media` (`moneypenny-media.service`) | `cargo build --release --manifest-path media/Cargo.toml` |
| **Application & Console** | `app/` virtualenv (`moneypenny-app.service`) | `uv sync --project app --frozen --all-extras` |
| **Native STT (optional)** | `~/.local/share/moneypenny/whisper.cpp/build/bin/whisper-server` (`moneypenny-whisper.service`) | `./scripts/build-whisper-server.sh` |
| **Container STT (optional)** | `localhost/moneypenny-whisper-server:latest` (`whisper-server.container`) | `podman build -t localhost/moneypenny-whisper-server:latest -f deploy/quadlets/whisper-server.Containerfile deploy/quadlets` |
| **Native TTS (optional)** | `moneypenny-tts.service` (`crispasr` on `127.0.0.1:8804`) | `./deploy/deploy-server.sh --with-tts` (installs the unit, does not start it) |
| **Embeddings** | `Qwen3-Embedding-0.6B-Q8_0.gguf` on `127.0.0.1:8081` | `./deploy/deploy-server.sh --with-embed` (installs the unit, does not start it) |
| **Reranker** | `qwen3-reranker-0.6b-q8_0.gguf` on `127.0.0.1:8082` | `./deploy/deploy-server.sh --with-rerank` (installs the unit, does not start it) |

Excluded from version control and backups of public trees:
- `~/.config/moneypenny/secrets.env` (`0600` runtime secrets)
- `data/moneypenny.db` (SQLite database), `data/doctrine/` (private org corpus), and `data/skills/` (private operator skills)
- Model weights (`models/whisper-cpp/ggml-large-v3-turbo.bin`, Piper `.onnx`, Silero VAD `.onnx`)

---

## Pre-Release Validation

Before tagging `vMAJOR.MINOR.PATCH` on `master`:

```bash
./scripts/ci-validate.sh
```

This verifies:
1. `cargo clippy --all-targets -- -D warnings` + all Rust unit tests (`tsclient-rs` + `moneypenny-media`)
2. `ruff check app/src app/tests`
3. `pytest -v app/tests` (including live Rust <-> Python UDS IPC roundtrip, `MixPcm` audio tee, and English-only source policy)
4. `bash -n` syntax validation across all deployment, build, and model-fetch scripts

---

## Deploying a Release (`bigboi`)

```bash
./deploy/deploy-server.sh                      # pull -> build release -> uv sync -> preserve units & restart -> verify
./deploy/deploy-server.sh --app-only           # skip Rust build & restart moneypenny-app only
./deploy/deploy-server.sh --with-native-stt    # also build & install native moneypenny-whisper.service
./deploy/deploy-server.sh --with-tts           # install moneypenny-tts.service; does not start it
./deploy/deploy-server.sh --with-embed         # install moneypenny-embed.service; does not start it
./deploy/deploy-server.sh --with-rerank        # install moneypenny-rerank.service; does not start it
./deploy/deploy-server.sh --verify             # run post-deploy assertions only
```

Post-deploy verification asserts:
1. Operator Console bound strictly to `127.0.0.1:3000`
2. `/api/health` reports `status: ok`, `ipc_connected: true`, `native: true`, `ts_connected: true`, and active `llm_model`
3. When `voice_mode` is `cascaded`, the configured `STT_HEALTH_URL` (default `http://127.0.0.1:9000/health`) responds healthy
