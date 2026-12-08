#!/usr/bin/env bash
#
# Moneypenny v2 deploy script for `bigboi` workstation (user systemd + Podman Quadlet).
# Runs locally on `bigboi` by default; set DEPLOY_HOST to target a remote SSH host.
#
# Usage:
#   ./deploy/deploy-server.sh                # pull -> build -> reload -> restart -> verify
#   ./deploy/deploy-server.sh --verify       # post-deploy assertions only
#   ./deploy/deploy-server.sh --no-pull      # deploy working tree as-is
#   ./deploy/deploy-server.sh --build-stt    # also rebuild whisper-server Quadlet image
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_HOST="${DEPLOY_HOST:-}"
DEPLOY_PATH="${DEPLOY_PATH:-$REPO_ROOT}"
DEPLOY_SSH_OPTS="${DEPLOY_SSH_OPTS:--o ClearAllForwardings=yes -o ConnectTimeout=20}"

VERIFY_ONLY=0
NO_PULL=0
BUILD_STT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify) VERIFY_ONLY=1 ;;
    --no-pull) NO_PULL=1 ;;
    --build-stt) BUILD_STT=1 ;;
    -h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "deploy: unknown argument: $1" >&2; exit 1 ;;
  esac
  shift
done

ok()   { echo "OK: $*"; }
warn() { echo "WARN: $*" >&2; }
die()  { echo "deploy: $*" >&2; exit 1; }

run_target() {
  local cmd
  cmd="cd $(printf '%q' "$DEPLOY_PATH") && $*"
  if [[ -n "$DEPLOY_HOST" ]]; then
    # shellcheck disable=SC2086
    ssh $DEPLOY_SSH_OPTS "$DEPLOY_HOST" bash -lc "$(printf '%q' "$cmd")"
  else
    bash -lc "$cmd"
  fi
}

verify() {
  local fail=0

  # 1. Admin console must bind strictly to loopback 127.0.0.1:3000
  local bind
  bind="$(run_target "ss -tlnp 2>/dev/null | grep ':3000 ' | awk '{print \$4}' | head -1")" || true
  if [[ "$bind" == "127.0.0.1:3000" ]]; then
    ok "Operator Console bound strictly to loopback ($bind)"
  else
    warn "Expected 127.0.0.1:3000 listener, got '${bind:-none}'"
    fail=1
  fi

  # 2. App health + Rust IPC + native Opus + TeamSpeak
  local health
  health="$(run_target "curl -fsS --max-time 10 http://127.0.0.1:3000/api/health")" || true
  if [[ "$health" == *'"status":"ok"'* ]]; then
    ok "moneypenny-app health ok"
  else
    warn "moneypenny-app health failed: ${health:-<no response>}"
    fail=1
  fi
  if [[ "$health" == *'"ipc_connected":true'* ]]; then
    ok "Rust <-> Python UDS IPC linked"
  else
    warn "Rust media IPC disconnected"
    fail=1
  fi
  if [[ "$health" == *'"native":true'* ]]; then
    ok "libopus native codec active"
  else
    warn "libopus native codec NOT active"
    fail=1
  fi
  if [[ "$health" == *'"ts_connected":true'* ]]; then
    ok "TeamSpeak 6 session live"
  else
    warn "TeamSpeak 6 session NOT connected"
    fail=1
  fi

  # 3. Resident GPU whisper-server Quadlet
  local stt
  stt="$(run_target "curl -fsS --max-time 5 http://127.0.0.1:9000/health")" || true
  if [[ -n "$stt" ]]; then
    ok "whisper-server Quadlet healthy"
  else
    warn "whisper-server did not answer on 127.0.0.1:9000/health"
    fail=1
  fi

  [[ $fail -eq 0 ]] || die "post-deploy verification FAILED"
  ok "all Moneypenny v2 post-deploy checks passed"
}

if [[ $VERIFY_ONLY -eq 1 ]]; then
  verify
  exit 0
fi

TARGET_DESC="${DEPLOY_HOST:-bigboi (local)}"
echo "==> Deploying Moneypenny v2 to $TARGET_DESC:$DEPLOY_PATH"

if [[ $NO_PULL -eq 0 ]]; then
  run_target "git pull --ff-only && git log --oneline -1"
fi

echo "==> Building moneypenny-media (Rust release)"
run_target "cargo build --release --manifest-path media/Cargo.toml"

echo "==> Syncing moneypenny-app (Python uv)"
run_target "uv sync --project app --frozen --all-extras"

if [[ $BUILD_STT -eq 1 ]]; then
  echo "==> Building whisper-server Vulkan Quadlet image"
  run_target "podman build -t localhost/moneypenny-whisper-server:latest -f deploy/quadlets/whisper-server.Containerfile deploy/quadlets"
fi

echo "==> Installing systemd user units & Quadlet"
if [[ "$DEPLOY_PATH" == *"|"* ]]; then
  die "DEPLOY_PATH cannot contain '|': $DEPLOY_PATH"
fi
run_target "mkdir -p ~/.config/systemd/user ~/.config/containers/systemd && \
  sed 's|/media/storage/moneypenny|$DEPLOY_PATH|g' deploy/systemd/moneypenny-media.service > ~/.config/systemd/user/moneypenny-media.service && \
  sed 's|/media/storage/moneypenny|$DEPLOY_PATH|g' deploy/systemd/moneypenny-app.service > ~/.config/systemd/user/moneypenny-app.service && \
  cp deploy/quadlets/whisper-server.container ~/.config/containers/systemd/ && \
  systemctl --user daemon-reload && \
  systemctl --user restart whisper-server.service || true && \
  systemctl --user enable moneypenny-media.service moneypenny-app.service && \
  systemctl --user restart moneypenny-media.service moneypenny-app.service"

sleep 2
verify
