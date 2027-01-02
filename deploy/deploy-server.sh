#!/usr/bin/env bash
#
# Moneypenny v2 deploy script for `bigboi` workstation and Linux user systemd hosts.
# Deploys moneypenny-media + moneypenny-app locally by default (set DEPLOY_HOST for SSH).
# Preserves existing ~/.config/systemd/user/*.service units unless --install-units is passed.
#
# Usage:
#   ./deploy/deploy-server.sh                    # pull -> build media -> sync app -> restart -> verify
#   ./deploy/deploy-server.sh --app-only         # skip cargo build & restart moneypenny-app only
#   ./deploy/deploy-server.sh --install-units    # overwrite ~/.config/systemd/user/moneypenny-*.service templates
#   ./deploy/deploy-server.sh --with-native-stt    # also build/install native moneypenny-whisper.service
#   ./deploy/deploy-server.sh --with-quadlet-stt   # also build/install Podman whisper-server Quadlet (alias: --build-stt)
#   ./deploy/deploy-server.sh --with-native-duplex # also install native moneypenny-duplex.service
#   ./deploy/deploy-server.sh --with-quadlet-duplex # also build/install Podman duplex-s2s Quadlet
#   ./deploy/deploy-server.sh --with-hailo-hub     # also install optional hailo-usb-hub.service
#   ./deploy/deploy-server.sh --with-neuralsplice  # also install optional neuralsplice.service
#   ./deploy/deploy-server.sh --verify             # post-deploy assertions only
#   ./deploy/deploy-server.sh --no-pull            # deploy working tree as-is
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_HOST="${DEPLOY_HOST:-}"
DEPLOY_PATH="${DEPLOY_PATH:-$REPO_ROOT}"
DEPLOY_SSH_OPTS="${DEPLOY_SSH_OPTS:--o ClearAllForwardings=yes -o ConnectTimeout=20}"

VERIFY_ONLY=0
NO_PULL=0
APP_ONLY=0
INSTALL_UNITS=0
WITH_NATIVE_STT=0
WITH_QUADLET_STT=0
WITH_NATIVE_DUPLEX=0
WITH_QUADLET_DUPLEX=0
WITH_HAILO_HUB=0
WITH_NEURALSPLICE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify) VERIFY_ONLY=1 ;;
    --no-pull) NO_PULL=1 ;;
    --app-only) APP_ONLY=1 ;;
    --install-units) INSTALL_UNITS=1 ;;
    --with-native-stt) WITH_NATIVE_STT=1 ;;
    --with-quadlet-stt|--build-stt) WITH_QUADLET_STT=1 ;;
    --with-native-duplex) WITH_NATIVE_DUPLEX=1 ;;
    --with-quadlet-duplex) WITH_QUADLET_DUPLEX=1 ;;
    --with-hailo-hub) WITH_HAILO_HUB=1 ;;
    --with-neuralsplice) WITH_NEURALSPLICE=1 ;;
    -h|--help) sed -n '2,18p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "deploy: unknown argument: $1" >&2; exit 1 ;;
  esac
  shift
done

if [[ $WITH_NATIVE_STT -eq 1 && $WITH_QUADLET_STT -eq 1 ]]; then
  echo "deploy: choose either --with-native-stt or --with-quadlet-stt, not both" >&2
  exit 1
fi
if [[ $WITH_NATIVE_DUPLEX -eq 1 && $WITH_QUADLET_DUPLEX -eq 1 ]]; then
  echo "deploy: choose either --with-native-duplex or --with-quadlet-duplex, not both" >&2
  exit 1
fi

if [[ "$DEPLOY_PATH" == *"|"* || "$DEPLOY_PATH" == *"'"* || "$DEPLOY_PATH" == *'"'* || "$DEPLOY_PATH" == *"\\"* || "$DEPLOY_PATH" == *"&"* ]]; then
  echo "deploy: unsupported special characters in DEPLOY_PATH: $DEPLOY_PATH" >&2
  exit 1
fi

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

install_unit() {
  local unit_name="$1"
  run_target "if [[ -f ~/.config/systemd/user/${unit_name} && ${INSTALL_UNITS} -eq 0 ]]; then
    echo 'OK: Preserving existing ~/.config/systemd/user/${unit_name} (use --install-units to overwrite)'
  else
    mkdir -p ~/.config/systemd/user
    sed \"s|/media/storage/moneypenny|${DEPLOY_PATH}|g\" deploy/systemd/${unit_name} > ~/.config/systemd/user/${unit_name}
    echo 'OK: Installed ~/.config/systemd/user/${unit_name}'
  fi"
}

check_port_9000_free_for() {
  local expected_unit="$1"
  local conflict
  conflict="$(run_target "if ! systemctl --user is-active --quiet ${expected_unit} && curl -fsS --max-time 2 http://127.0.0.1:9000/health >/dev/null 2>&1; then echo 1; fi")" || true
  if [[ "$conflict" == "1" ]]; then
    die "127.0.0.1:9000 is already served by another STT process (not ${expected_unit}). Stop it first or omit the STT installer flag."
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

  # 3. External/resident STT or Duplex S2S check
  if [[ "$health" == *'"voice_mode":"cascaded"'* ]]; then
    local stt_url="${STT_HEALTH_URL:-http://127.0.0.1:9000/health}"
    local stt
    stt="$(run_target "curl -fsS --max-time 5 $(printf '%q' "$stt_url")")" || true
    if [[ -n "$stt" ]]; then
      ok "STT endpoint healthy ($stt_url)"
    else
      warn "STT endpoint did not answer on $stt_url (check Docker/systemd STT or voice.whisper_url)"
      fail=1
    fi
  elif [[ "$health" == *'"voice_mode":"duplex"'* ]]; then
    local duplex_url="${DUPLEX_HEALTH_URL:-http://127.0.0.1:8999/health}"
    local dup
    dup="$(run_target "curl -fsS --max-time 5 $(printf '%q' "$duplex_url")")" || true
    if [[ -n "$dup" ]]; then
      ok "Duplex S2S endpoint healthy ($duplex_url)"
    else
      warn "Duplex S2S endpoint did not answer on $duplex_url (check duplex-s2s container or moneypenny-duplex.service)"
      fail=1
    fi
  else
    ok "Voice health probe skipped (voice_mode is off)"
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

if [[ $APP_ONLY -eq 0 ]]; then
  echo "==> Building moneypenny-media (Rust release)"
  run_target "cargo build --release --manifest-path media/Cargo.toml"
else
  echo "==> Skipping Rust build (--app-only)"
fi

echo "==> Syncing moneypenny-app (Python uv)"
run_target "uv sync --project app --frozen --all-extras"

if [[ $WITH_NATIVE_STT -eq 1 ]]; then
  check_port_9000_free_for "moneypenny-whisper.service"
  echo "==> Building native whisper-server"
  run_target "./scripts/build-whisper-server.sh"
  install_unit "moneypenny-whisper.service"
  run_target "systemctl --user daemon-reload && systemctl --user enable moneypenny-whisper.service && systemctl --user restart moneypenny-whisper.service"
elif [[ $WITH_QUADLET_STT -eq 1 ]]; then
  check_port_9000_free_for "whisper-server.service"
  echo "==> Building & installing Podman whisper-server Quadlet"
  run_target "podman build -t localhost/moneypenny-whisper-server:latest -f deploy/quadlets/whisper-server.Containerfile deploy/quadlets && \
    mkdir -p ~/.config/containers/systemd && \
    cp deploy/quadlets/whisper-server.container ~/.config/containers/systemd/ && \
    systemctl --user daemon-reload && \
    systemctl --user restart whisper-server.service"
fi

if [[ $WITH_NATIVE_DUPLEX -eq 1 ]]; then
  echo "==> Installing native moneypenny-duplex.service"
  install_unit "moneypenny-duplex.service"
  run_target "systemctl --user daemon-reload && systemctl --user enable moneypenny-duplex.service && systemctl --user restart moneypenny-duplex.service"
elif [[ $WITH_QUADLET_DUPLEX -eq 1 ]]; then
  echo "==> Building & installing Podman duplex-s2s Quadlet"
  run_target "podman build -t localhost/moneypenny-duplex-s2s:latest -f deploy/quadlets/duplex-s2s.Containerfile . && \
    mkdir -p ~/.config/containers/systemd && \
    cp deploy/quadlets/duplex-s2s.container ~/.config/containers/systemd/ && \
    systemctl --user daemon-reload && \
    systemctl --user restart duplex-s2s.service"
fi

if [[ $WITH_HAILO_HUB -eq 1 ]]; then
  echo "==> Installing optional hailo-usb-hub.service"
  install_unit "hailo-usb-hub.service"
  run_target "systemctl --user daemon-reload && systemctl --user enable hailo-usb-hub.service && systemctl --user restart hailo-usb-hub.service"
fi

if [[ $WITH_NEURALSPLICE -eq 1 ]]; then
  echo "==> Installing optional neuralsplice.service"
  install_unit "neuralsplice.service"
  run_target "systemctl --user daemon-reload && systemctl --user enable neuralsplice.service && systemctl --user restart neuralsplice.service"
fi

echo "==> Installing/preserving user systemd units & restarting services"
if [[ $APP_ONLY -eq 0 ]]; then
  install_unit "moneypenny-media.service"
fi
install_unit "moneypenny-app.service"

if [[ $APP_ONLY -eq 1 ]]; then
  run_target "systemctl --user daemon-reload && systemctl --user restart moneypenny-app.service"
else
  run_target "systemctl --user daemon-reload && systemctl --user enable moneypenny-media.service moneypenny-app.service && systemctl --user restart moneypenny-media.service moneypenny-app.service"
fi

sleep 2
verify
