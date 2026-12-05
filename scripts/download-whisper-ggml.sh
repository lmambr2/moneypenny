#!/usr/bin/env bash
# Download whisper.cpp ggml weights for the Moneypenny v2 Vulkan whisper-server Quadlet.
#
#   ./scripts/download-whisper-ggml.sh                       # large-v3-turbo -> ./models/whisper-cpp
#   ./scripts/download-whisper-ggml.sh medium.en
#   ./scripts/download-whisper-ggml.sh --dir /media/storage/moneypenny/models/whisper-cpp large-v3-turbo
#
# Primary source: Hugging Face ggerganov/whisper.cpp
set -euo pipefail

OUT_DIR="${STT_MODELS_DIR:-./models/whisper-cpp}"
MODELS=()

usage() {
  cat <<'EOF'
Usage: ./scripts/download-whisper-ggml.sh [--dir DIR] [MODEL ...]

Models: tiny base small medium medium.en large-v3 large-v3-turbo
Default model: large-v3-turbo
Default dir:   ./models/whisper-cpp  (or $STT_MODELS_DIR)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --dir) OUT_DIR="${2:?}"; shift 2 ;;
    -*) echo "unknown: $1" >&2; usage; exit 1 ;;
    *) MODELS+=("$1"); shift ;;
  esac
done
if [ ${#MODELS[@]} -eq 0 ]; then
  MODELS=(large-v3-turbo)
fi

mkdir -p "$OUT_DIR"
BASE_URL="${WHISPER_GGML_BASE_URL:-https://huggingface.co/ggerganov/whisper.cpp/resolve/main}"

have() { command -v "$1" >/dev/null 2>&1; }
if have curl; then
  fetch() { curl -fL --retry 3 --retry-delay 2 -o "$2" "$1"; }
elif have wget; then
  fetch() { wget -O "$2" "$1"; }
else
  echo "need curl or wget" >&2
  exit 1
fi

for m in "${MODELS[@]}"; do
  name="ggml-${m}.bin"
  dest="${OUT_DIR}/${name}"
  if [ -f "$dest" ] && [ -s "$dest" ]; then
    echo "OK exists: $dest ($(du -h "$dest" | awk '{print $1}'))"
    continue
  fi
  url="${BASE_URL}/${name}"
  echo "GET $url -> $dest"
  tmp="${dest}.partial"
  fetch "$url" "$tmp"
  mv "$tmp" "$dest"
  echo "OK $dest ($(du -h "$dest" | awk '{print $1}'))"
done

echo
echo "Next (Moneypenny v2 Quadlet):"
echo "  Verify Volume= in deploy/quadlets/whisper-server.container points to $(realpath "$OUT_DIR")"
echo "  systemctl --user daemon-reload && systemctl --user restart whisper-server.service"
