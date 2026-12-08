# Moneypenny v2 — Releases & Deployment Artifacts

Moneypenny v2 deploys directly from git onto the `bigboi` x86_64 Linux workstation using two hardened user `systemd` units and one rootless Podman Quadlet. There are zero Node/npm build steps and zero `docker-compose` / `podman-compose` overlays.

> Legacy releases remain archived permanently at git tags `archive/rust-v1` and `archive/node-bot-final`.

---

## Release Layout

| Component | Artifact / Unit | Build / Sync Command |
|-----------|-----------------|----------------------|
| **Media Appliance** | `media/target/release/moneypenny-media` (`moneypenny-media.service`) | `cargo build --release --manifest-path media/Cargo.toml` |
| **Application & Console** | `app/` virtualenv (`moneypenny-app.service`) | `uv sync --project app --frozen --all-extras` |
| **Resident Vulkan STT** | `localhost/moneypenny-whisper-server:latest` (`whisper-server.container`) | `podman build -t localhost/moneypenny-whisper-server:latest -f deploy/quadlets/whisper-server.Containerfile deploy/quadlets` |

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
3. `pytest -v app/tests` (including live Rust <-> Python UDS IPC roundtrip + `MixPcm` audio tee + English-only source policy)
4. `bash -n` syntax validation across all deployment and model-fetch scripts

---

## Deploying a Release (`bigboi`)

```bash
./deploy/deploy-server.sh              # pull -> build release -> uv sync -> daemon-reload & restart -> verify
./deploy/deploy-server.sh --build-stt  # also rebuild the Vulkan whisper-server Quadlet image
./deploy/deploy-server.sh --verify     # run post-deploy assertions only
```

Post-deploy verification asserts:
1. Operator Console bound strictly to `127.0.0.1:3000`
2. `/api/health` reports `status: ok`, `ipc_connected: true`, `native: true`, `ts_connected: true`, and active `llm_model`
3. Resident Vulkan `whisper-server` responds healthy on `127.0.0.1:9000/health`
