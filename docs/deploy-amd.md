# GPU Inference & Deployment Guide (`bigboi` & Linux Workstations)

Moneypenny v2 runs with **two hardened user `systemd` services** (`moneypenny-media.service`, `moneypenny-app.service`), **host GPU LLM serving** (`Ollama` or `llama-server` + `llama-swap`), and **any OpenAI `/v1/audio/transcriptions` or `whisper.cpp` `/inference` STT server**.

---

## 1. Speech-to-Text (STT) Backend Options

Pick whichever STT runtime fits your host (`voice.whisper_url`, default `http://127.0.0.1:9000`):

- **Option A — Native Host `whisper-server` (Zero Containers):**
  Build `whisper-server` directly for CUDA, Vulkan, or CPU using `./scripts/build-whisper-server.sh`, or let the deploy script build and enable `moneypenny-whisper.service`:
  ```bash
  ./deploy/deploy-server.sh --with-native-stt
  ```
- **Option B — Container (`Docker` or `Podman Quadlet`):**
  Build once from `deploy/quadlets/whisper-server.Containerfile` and run under Docker or Podman (`./deploy/deploy-server.sh --with-quadlet-stt` installs the Podman Quadlet if port `9000` is free).
  On dual-GPU AMD hosts where `renderD128` is display output and `renderD129` is the discrete compute card, pass **only** `/dev/dri/renderD129` with `GroupAdd=keep-groups` and no `:Z` SELinux label.
- **Option C — Existing OpenAI `/v1` Audio Endpoint:**
  Point `voice.whisper_url` at any OpenAI-compatible server (e.g. `http://127.0.0.1:8000/v1`), optionally set `voice.whisper_model`, and place an API key in `STT_API_KEY` inside `~/.config/moneypenny/secrets.env` if required.

Check detected GPU & VRAM headroom anytime with:
```bash
./scripts/detect-gpu.sh
./scripts/check-analyst-vram.sh
```

---

## 2. Recommended Model Stack (32 GB VRAM)

| Role | Default Model | Serving Path |
|------|---------------|--------------|
| **Primary Chat + Tool Calling + Vision OCR** | `hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL` | Host `Ollama` (`127.0.0.1:11434/v1`) or `llama-server` (`num_ctx=65536`) |
| **Deep Analyst (`!analyst`)** | `gemma-4-31b-it` | Host `Ollama` / `llama-swap` (`analyst_max_tokens=16384`) |
| **Dense Embeddings (RAG / Memory / KG)** | `BAAI/bge-large-en-v1.5` | `/v1/embeddings` |
| **Speech-to-Text (STT)** | `ggml-large-v3-turbo.bin` | Native `moneypenny-whisper.service`, Docker/Podman, or `/v1/audio/transcriptions` |
| **Text-to-Speech (TTS)** | `en_GB-cori-medium.onnx` | Resident in-process `PiperVoice` (CPU, ~30 ms synthesis) |
| **Voice Activity Detection** | `silero_vad.onnx` (v5) | Resident in-process ONNX Runtime (`512`-sample frames) |

Fetch voice weights with:
```bash
./scripts/download-whisper-ggml.sh --dir /media/storage/moneypenny/models/whisper-cpp large-v3-turbo
./scripts/download-piper-voice.sh en_GB-cori-medium /opt/moneypenny/models/piper
./scripts/download-silero-vad.sh
```

---

## 3. Secrets, Drop-Ins & Service Lifecycle (`bigboi`)

1. Copy `deploy/systemd/moneypenny.env.example` to `~/.config/moneypenny/secrets.env` (`chmod 0600`).
2. Put host-specific `systemd` settings (such as `RequiresMountsFor=/Solemnace/WOPR/Media/Music` or `After=mp-strata-qwen36.service`) into drop-in files like `~/.config/systemd/user/moneypenny-app.service.d/override.conf` and `~/.config/systemd/user/moneypenny-media.service.d/override.conf`.
3. Deploy cleanly:
   - `./deploy/deploy-server.sh` — builds Rust/Python and restarts `moneypenny-media` + `moneypenny-app` **without** overwriting existing `~/.config/systemd/user/*.service` files or installing containers.
   - `./deploy/deploy-server.sh --app-only` — syncs Python only and restarts `moneypenny-app.service`.
   - `./deploy/deploy-server.sh --install-units` — overwrites base unit files from `deploy/systemd/*.service` templates (drop-ins remain untouched).
   - `./deploy/deploy-server.sh --with-native-duplex` — installs and starts `moneypenny-duplex.service` (`moneypenny serve-duplex` on `127.0.0.1:8999`).
   - `./deploy/deploy-server.sh --with-quadlet-duplex` — builds and installs `deploy/quadlets/duplex-s2s.container` on `renderD129`.
4. Open the loopback-bound Operator Console locally at `http://127.0.0.1:3000` (or forward via SSH from another machine: `ssh -L 3000:127.0.0.1:3000 bigboi`).
