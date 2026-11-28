#!/usr/bin/env bash
# Recommend compose voice profile + Whisper STT_MODEL for this host.
# Usage: ./scripts/voice-profile.sh
# See: docs/voice-backends.md  docs/gpu-amd.md
set -euo pipefail

ARCH="$(uname -m)"
HAS_NVIDIA=0
HAS_AMD=0
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
  HAS_NVIDIA=1
fi
if command -v lspci >/dev/null 2>&1 && lspci 2>/dev/null | grep -qiE 'VGA.*(AMD|ATI)|Display.*AMD'; then
  HAS_AMD=1
fi

echo "arch=$ARCH nvidia=$HAS_NVIDIA amd=$HAS_AMD"
echo "# STT: whisper.cpp. TTS: Piper."
echo

if [[ "$HAS_AMD" -eq 1 ]]; then
  cat <<EOF
# Server + AMD — whisper.cpp Vulkan
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
COMPOSE_PROFILES=core,ollama,rag,voice-server
STT_MODEL=medium
STT_DEVICE=vulkan
STT_BACKEND=whisper-cpp
WHISPER_VULKAN=1
RENDER_GID=\$(getent group render | cut -d: -f3)
VIDEO_GID=\$(getent group video | cut -d: -f3)
# Download: ./scripts/download-whisper-ggml.sh --dir ./models/whisper-cpp medium
EOF
elif [[ "$HAS_NVIDIA" -eq 1 ]]; then
  cat <<EOF
# Server + NVIDIA — whisper.cpp or faster-whisper
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
COMPOSE_PROFILES=core,ollama,rag,voice-server
STT_MODEL=medium
STT_DEVICE=cuda
STT_BACKEND=whisper-cpp
EOF
else
  cat <<EOF
# Server CPU
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
COMPOSE_PROFILES=core,ollama,rag,voice-server
STT_MODEL=medium
STT_DEVICE=cpu
STT_BACKEND=whisper-cpp
EOF
fi

echo
echo "# Docs: docs/voice-backends.md  docs/gpu-amd.md"
