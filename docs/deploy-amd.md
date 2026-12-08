# AMD GPU Inference & Deployment Guide (`bigboi` Workstation)

Moneypenny v2 runs locally on the `bigboi` x86_64 Linux workstation with an AMD GPU using **two local user `systemd` services** (`moneypenny-media.service`, `moneypenny-app.service`), **host GPU LLM serving** (`Ollama` ROCm or `llama-server` + `llama-swap`), and **one rootless Podman Quadlet** (`whisper-server.container`).

---

## 1. GPU Isolation (`renderD129` vs. `renderD128`)

On dual-GPU workstations where `renderD128` drives display output and `renderD129` is the discrete AMD compute card:
- Always pass **only** `AddDevice=/dev/dri/renderD129:/dev/dri/renderD129` in `deploy/quadlets/whisper-server.container`.
- Keep `GroupAdd=keep-groups` enabled in `whisper-server.container` so rootless Podman retains your user's `render` and `video` supplementary group memberships (required to open `/dev/dri/renderD129`).
- Never append `:Z` SELinux relabeling to host model bind mounts (`Volume=/media/storage/moneypenny/models/whisper-cpp:/models:ro`).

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
| **Speech-to-Text (STT)** | `ggml-large-v3-turbo.bin` | `whisper-server` Vulkan Quadlet (`127.0.0.1:9000`) |
| **Text-to-Speech (TTS)** | `en_GB-cori-medium.onnx` | Resident in-process `PiperVoice` (CPU, ~30 ms synthesis) |
| **Voice Activity Detection** | `silero_vad.onnx` (v5) | Resident in-process ONNX Runtime (`512`-sample frames) |

Fetch voice weights with:
```bash
./scripts/download-whisper-ggml.sh --dir /media/storage/moneypenny/models/whisper-cpp large-v3-turbo
./scripts/download-piper-voice.sh en_GB-cori-medium /opt/moneypenny/models/piper
./scripts/download-silero-vad.sh
```

---

## 3. Secrets & Service Lifecycle (`bigboi`)

1. Copy `deploy/systemd/moneypenny.env.example` to `~/.config/moneypenny/secrets.env` (`chmod 0600`).
2. On `bigboi`, run `./deploy/deploy-server.sh --build-stt` on initial install (and `./deploy/deploy-server.sh` on subsequent local updates). Set `DEPLOY_PATH` if your checkout lives outside the script directory.
3. Open the loopback-bound Operator Console locally at `http://127.0.0.1:3000` (or forward via SSH from another machine: `ssh -L 3000:127.0.0.1:3000 bigboi`).
