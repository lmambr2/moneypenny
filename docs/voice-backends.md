# Voice backends — Whisper (`whisper.cpp`) + Piper

Moneypenny does **not** embed STT/TTS. The Rust bot (`crates/mp-voice`) calls HTTP sidecars.

| Role | Client | Contract |
|------|--------|----------|
| STT | `HttpSttClient` | `GET /health`, `POST /asr`, `POST /asr/stream`, `DELETE /asr/stream` |
| TTS | `HttpTtsClient` | `POST /v1/audio/speech` → audio bytes |

**Canonical TTS:** Piper **`en_GB-cori-medium`** (British female, medium quality).  
Samples: [rhasspy.github.io/piper-samples](https://rhasspy.github.io/piper-samples/) · models: [huggingface.co/rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices) (`en/en_GB/…`).  
Download helper: `./scripts/download-piper-voice.sh [en_GB-cori-medium]`.  
Compose mounts a **`piper-models` volume** at `/models` (overrides image-baked weights). After a voice upgrade, place the `.onnx` + `.onnx.json` into that volume, recreate `piper-tts`, then in Settings click **Clear TTS bumper cache** → **Pre-generate bumpers**.

**Canonical STT:** `services/stt-whisper-cpp` (Vulkan on AMD / CPU fallback).  
**No** English-word → command alias tables.  
**No** KWS on the Whisper path → enable `voice.textWakeFallback`.

---

## Services & profiles

| Profile | Service | Image | Default model | Accelerator |
|---------|---------|-------|---------------|-------------|
| **`voice-server`** | `stt-whisper` | `services/stt-whisper-cpp` | `medium` (optional `large-v3`) | **Vulkan** (AMD) / CPU |
| **`voice-server`** | `piper-tts` | `services/piper-tts` | `en_GB-cori-medium` | CPU |
| **`voice-dev`** | `stt-mock` | `services/stt-mock` | mock | CI only |

```bash
# Server (AMD Vulkan — medium default)
export STT_MODEL=medium STT_DEVICE=vulkan WHISPER_VULKAN=1
export RENDER_GID=$(getent group render | cut -d: -f3)
export VIDEO_GID=$(getent group video | cut -d: -f3)
./scripts/download-whisper-ggml.sh --dir ./models/whisper-cpp medium
docker compose -f docker-compose.yml -f docker-compose.server.yml \
  --profile voice-server up -d --build
```

Smoke: `./scripts/voice-smoke.sh` · `./scripts/voice-profile.sh`

---

## Model assets (`whisper.cpp`)

Volume / bind `models/whisper-cpp` → `/models`: `ggml-tiny.bin`, `ggml-base.bin`,
`ggml-small.bin`, `ggml-medium.bin`, `ggml-large-v3.bin`.

---

## Bot Settings

```json
{
  "voice": {
    "enabled": true,
    "sttUrl": "http://stt-whisper:9000",
    "ttsUrl": "http://piper-tts:8880",
    "ttsVoice": "en_GB-cori-medium",
    "textWakeFallback": true,
    "requireWatchword": true
  }
}
```
