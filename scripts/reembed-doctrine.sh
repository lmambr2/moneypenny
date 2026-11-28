#!/usr/bin/env bash
# Full doctrine re-embed → TurboVec (force). Uses the running Rust bot's admin HTTP API.
#
# Usage (from repo root, stack up with rag profile):
#   ADMIN_COOKIE='moneypenny_session=...' ./scripts/reembed-doctrine.sh
#   ADMIN_COOKIE='moneypenny_session=...' ./scripts/reembed-doctrine.sh --wipe-index
#   BOT_URL=http://127.0.0.1:3000 ADMIN_COOKIE='moneypenny_session=...' ./scripts/reembed-doctrine.sh
#
# Alternatively, use MCP (`doctrine_reindex`) or run `!reindex` in TeamSpeak chat.

set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

WIPE=0
BOT_URL="${BOT_URL:-http://127.0.0.1:3000}"

for a in "$@"; do
  case "$a" in
    --wipe-index) WIPE=1 ;;
    -h|--help)
      sed -n '2,10p' "$0"
      exit 0
      ;;
  esac
done

DC=(docker compose -f docker-compose.yml -f docker-compose.server.yml)

if [ "$WIPE" -eq 1 ]; then
  echo "Wiping TurboVec collection artifacts for moneypenny_docs…"
  "${DC[@]}" exec -T turbovec python3 - <<'PY' || true
from pathlib import Path
import sqlite3
data = Path("/data")
for p in data.glob("moneypenny_docs*"):
    print("remove", p)
    p.unlink(missing_ok=True)
db = data / "payloads.sqlite"
if db.exists():
    c = sqlite3.connect(str(db))
    c.execute("DELETE FROM points WHERE collection = ?", ("moneypenny_docs",))
    c.execute("DELETE FROM collections WHERE name = ?", ("moneypenny_docs",))
    c.commit()
    print("cleared sqlite rows for moneypenny_docs")
PY
  "${DC[@]}" restart turbovec
  sleep 2
fi

if [ -z "${ADMIN_COOKIE:-}" ]; then
  echo "Set ADMIN_COOKIE='moneypenny_session=<token>' (or trigger !reindex in TeamSpeak / Settings → Doctrine)." >&2
  exit 1
fi

ORIGIN="${BOT_URL%/}"
echo "Triggering full doctrine reindex via ${ORIGIN}/api/rag/doctrine/reindex…"
curl -fsS -X POST "${ORIGIN}/api/rag/doctrine/reindex" \
  -H "Content-Type: application/json" \
  -H "Origin: ${ORIGIN}" \
  -H "Cookie: ${ADMIN_COOKIE}" \
  -d '{}'
echo
