#!/usr/bin/env bash
# Resident CosyVoice3-RL. CrispASR v0.8.61 has --ref-text, not --ref-text-file.
# This reads the transcript file so a multi-word line survives systemd.
set -euo pipefail

: "${CRISPASR_BIN:?set CRISPASR_BIN}"
: "${TTS_MODEL:?set TTS_MODEL to the llm-rl GGUF}"
: "${TTS_VOICE:?set TTS_VOICE to the reference wav}"
: "${TTS_REF_TEXT_FILE:?set TTS_REF_TEXT_FILE}"

if [[ ! -f "$TTS_REF_TEXT_FILE" ]]; then
  echo "moneypenny-tts: missing reference transcript: $TTS_REF_TEXT_FILE" >&2
  exit 1
fi
ref="$(<"$TTS_REF_TEXT_FILE")"
if [[ -z "${ref//[[:space:]]/}" ]]; then
  echo "moneypenny-tts: reference transcript is empty: $TTS_REF_TEXT_FILE" >&2
  exit 1
fi

exec "$CRISPASR_BIN" \
  --server \
  --host "${TTS_HOST:-127.0.0.1}" \
  --port "${TTS_PORT:-8804}" \
  --backend cosyvoice3-tts-rl \
  -m "$TTS_MODEL" \
  --voice "$TTS_VOICE" \
  --ref-text "$ref" \
  --i-have-rights \
  --no-spoken-disclaimer \
  --no-c2pa \
  --accept-marking-responsibility
