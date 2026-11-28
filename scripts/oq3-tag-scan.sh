#!/usr/bin/env bash
# OQ3 — embedded tag coverage scan (radio.md §15.3).
# Scans audio files under a host music directory using ffprobe (no Node runtime required).
#
# Usage:
#   ./scripts/oq3-tag-scan.sh [host-music-dir]
# Default: <repo>/music
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST_MUSIC="${1:-$ROOT/music}"

if [[ ! -d "$HOST_MUSIC" ]]; then
  echo "FAIL: music dir not found: $HOST_MUSIC" >&2
  exit 1
fi

if ! command -v ffprobe >/dev/null 2>&1; then
  echo "FAIL: ffprobe not found in PATH (install ffmpeg)" >&2
  exit 1
fi

python3 - "$HOST_MUSIC" <<'PY'
import json, pathlib, subprocess, sys

root = pathlib.Path(sys.argv[1])
exts = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac", ".wma", ".opus"}
total = tagged_title = tagged_artist = tagged_genre = 0

for p in sorted(root.rglob("*")):
    if not p.is_file() or p.suffix.lower() not in exts:
        continue
    total += 1
    proc = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(p)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        continue
    tags = json.loads(proc.stdout or "{}").get("format", {}).get("tags", {}) or {}
    lower = {k.lower(): str(v).strip() for k, v in tags.items() if v}
    if lower.get("title"):
        tagged_title += 1
    if lower.get("artist"):
        tagged_artist += 1
    if lower.get("genre"):
        tagged_genre += 1

print(json.dumps({
    "dir": str(root),
    "total": total,
    "withTitle": tagged_title,
    "withArtist": tagged_artist,
    "withGenre": tagged_genre,
}, indent=2))
PY