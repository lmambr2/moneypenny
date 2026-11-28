#!/usr/bin/env bash
# Moneypenny — one-command installer (x86_64 server stack).
#
#   curl -fsSL https://raw.githubusercontent.com/lmambr2/moneypenny/master/install.sh | bash
#   # ...or, from a clone:
#   ./install.sh                 # text-interactive wizard when a TTY is available
#   ./install.sh -y              # non-interactive (auto defaults)
#   ./install.sh --interactive   # force wizard
#
# Idempotent. Flags set defaults / skip wizard when -y is used.

set -euo pipefail

REPO_URL="${MONEYPENNY_REPO:-https://github.com/lmambr2/moneypenny.git}"

# ── defaults / flags ─────────────────────────────────────────────────────────
LLM="auto"; MODEL=""; INSTALL_DIR="moneypenny"; BRANCH="master"
WITH_VOICE=0; WITH_SERVER=0; WITH_RAG=0; WITH_MEMORY=0; NO_BUILD=0; ASSUME_YES=0
# interactive: auto = wizard on TTY unless -y; 1 = force; 0 = never
INTERACTIVE="auto"
FLAG_LLM=0; FLAG_MODEL=0; FLAG_VOICE=0; FLAG_RAG=0; FLAG_SERVER=0; FLAG_MEMORY=0

# ── pretty logging ───────────────────────────────────────────────────────────
if [ -t 1 ]; then
  c_b=$'\033[1m'; c_g=$'\033[32m'; c_y=$'\033[33m'; c_r=$'\033[31m'; c_c=$'\033[36m'; c_d=$'\033[2m'; c_0=$'\033[0m'
else c_b=""; c_g=""; c_y=""; c_r=""; c_c=""; c_d=""; c_0=""; fi
say()  { echo "${c_c}::${c_0} $*"; }
ok()   { echo "${c_g}✓${c_0} $*"; }
warn() { echo "${c_y}!${c_0} $*" >&2; }
die()  { echo "${c_r}✗ $*${c_0}" >&2; exit 1; }

usage() {
  cat <<'EOF'
Moneypenny — one-command installer.

  ./install.sh                 # interactive wizard (TTY)
  ./install.sh -y              # non-interactive auto defaults
  curl … | bash                # interactive if a TTY is attached

Usage: ./install.sh [options]
  --interactive                force the text wizard
  --non-interactive, -y        no prompts; use flags + auto defaults
  --llm <ollama|URL>           LLM backend (default: ollama, or http(s)://URL)
  --model <name>               LLM model (default: Gemma 4 12B QAT)
  --with-voice                 enable Whisper (whisper.cpp) + Piper TTS
  --with-voice-server          alias for --with-voice
  --no-voice                   disable voice
  --with-server                also start a TeamSpeak 6 server container
  --with-rag                   TurboVec + embedding model (knowledge base)
  --no-rag                     disable RAG
  --with-memory                MemPalace bridge (semantic memory + KG)
  --no-memory                  disable MemPalace profile
  --dir <path>                 install dir when bootstrapping (default: ./moneypenny)
  --branch <name>              git branch to clone (default: master)
  --no-build                   don't rebuild images
  -h, --help                   show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --interactive) INTERACTIVE=1 ;;
    --non-interactive) INTERACTIVE=0; ASSUME_YES=1 ;;
    --edition)
      # Accepted for backwards CLI compatibility; only server exists.
      case "${2:?}" in server|auto) ;; *) die "Only server edition is supported (SBC/Rockchip was removed)." ;; esac
      shift ;;
    --llm) LLM="${2:?}"; FLAG_LLM=1; shift ;;
    --model) MODEL="${2:?}"; FLAG_MODEL=1; shift ;;
    --with-voice|--with-voice-server) WITH_VOICE=1; FLAG_VOICE=1 ;;
    --no-voice) WITH_VOICE=0; FLAG_VOICE=1 ;;
    --with-server) WITH_SERVER=1; FLAG_SERVER=1 ;;
    --with-rag) WITH_RAG=1; FLAG_RAG=1 ;;
    --no-rag) WITH_RAG=0; FLAG_RAG=1 ;;
    --with-memory) WITH_MEMORY=1; FLAG_MEMORY=1 ;;
    --no-memory) WITH_MEMORY=0; FLAG_MEMORY=1 ;;
    --dir) INSTALL_DIR="${2:?}"; shift ;;
    --branch) BRANCH="${2:?}"; shift ;;
    --no-build) NO_BUILD=1 ;;
    -y|--yes) ASSUME_YES=1; INTERACTIVE=0 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1 (try --help)" ;;
  esac
  shift
done

# True only if /dev/tty can actually be opened (avoids ENXIO in headless/CI containers).
has_tty() {
  (: < /dev/tty) 2>/dev/null
}

# I/O that works when piped via curl|bash (reads/writes /dev/tty when openable).
_prompt() {
  if has_tty; then printf '%s' "$*" > /dev/tty; else printf '%s' "$*"; fi
}
_echo_tty() {
  if has_tty; then echo "$@" > /dev/tty; else echo "$@"; fi
}

# confirm "question" [default_yes=1]
confirm() {
  local q="$1" def="${2:-1}" ans
  [ "$ASSUME_YES" -eq 1 ] && return 0
  if has_tty; then
    printf '%s %s ' "$q" "$([ "$def" -eq 1 ] && echo '[Y/n]' || echo '[y/N]')" > /dev/tty
    read -r ans < /dev/tty || ans=""
  elif [ -t 0 ]; then
    printf '%s %s ' "$q" "$([ "$def" -eq 1 ] && echo '[Y/n]' || echo '[y/N]')"
    read -r ans || ans=""
  else
    ans=""
  fi
  ans="${ans:-$([ "$def" -eq 1 ] && echo y || echo n)}"
  [[ "$ans" =~ ^[Yy] ]]
}

# ask_line "prompt" "default" → sets REPLY
ask_line() {
  local q="$1" def="${2:-}" ans
  if [ -n "$def" ]; then
    _prompt "${q} [${def}]: "
  else
    _prompt "${q}: "
  fi
  if has_tty; then
    read -r ans < /dev/tty || ans=""
  elif [ -t 0 ]; then
    read -r ans || ans=""
  else
    ans=""
  fi
  REPLY="${ans:-$def}"
}

# ask_menu "prompt" default_index item1 item2 ... → sets REPLY to 1-based index
ask_menu() {
  local q="$1" def="$2"; shift 2
  local items=("$@") n=${#items[@]} i ans
  _echo_tty ""
  _echo_tty "${c_b}${q}${c_0}"
  for i in "${!items[@]}"; do
    local mark=" "
    [ "$((i + 1))" -eq "$def" ] && mark="*"
    _echo_tty "  ${mark} $((i + 1))) ${items[$i]}"
  done
  _prompt "  Choice [1-${n}] (default ${def}): "
  if has_tty; then
    read -r ans < /dev/tty || ans=""
  elif [ -t 0 ]; then
    read -r ans || ans=""
  else
    ans=""
  fi
  ans="${ans:-$def}"
  if ! [[ "$ans" =~ ^[0-9]+$ ]] || [ "$ans" -lt 1 ] || [ "$ans" -gt "$n" ]; then
    warn "Invalid choice — using ${def}."
    ans="$def"
  fi
  REPLY="$ans"
}

have() { command -v "$1" >/dev/null 2>&1; }

# True if we should run the text wizard.
want_interactive() {
  [ "$ASSUME_YES" -eq 1 ] && return 1
  [ "$INTERACTIVE" = "0" ] && return 1
  [ "$INTERACTIVE" = "1" ] && return 0
  [ -t 0 ] || has_tty
}

echo "${c_b}┌─ Moneypenny installer ────────────────────────────────────┐${c_0}"
echo "${c_b}│${c_0} self-hosted TS6 AI + music assistant                      ${c_b}│${c_0}"
echo "${c_b}└───────────────────────────────────────────────────────────┘${c_0}"

# ── 1. locate (or fetch) the repo ────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/docker-compose.yml" ] && [ -d "$SCRIPT_DIR/crates" ]; then
  cd "$SCRIPT_DIR"
  ok "Running inside the Moneypenny repo ($(pwd))"
else
  say "Bootstrapping into ./$INSTALL_DIR"
  have git || die "git is required to fetch Moneypenny. Install git and re-run."
  if [ -d "$INSTALL_DIR/.git" ]; then
    ok "Existing clone found — updating"
    git -C "$INSTALL_DIR" pull --ff-only || warn "git pull failed; continuing with current checkout."
  else
    git clone --branch "$BRANCH" --depth 1 "$REPO_URL" "$INSTALL_DIR" \
      || die "git clone failed ($REPO_URL)."
  fi
  cd "$INSTALL_DIR"
fi

# ── 2. detect hardware ───────────────────────────────────────────────────────
ARCH="$(uname -m)"
HAS_NVIDIA=0
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
  HAS_NVIDIA=1
fi
HAS_AMD=0
if command -v rocm-smi >/dev/null 2>&1 || [ -e /dev/kfd ]; then
  HAS_AMD=1
fi

say "Host: arch=${c_b}${ARCH}${c_0}$([ "$HAS_NVIDIA" -eq 1 ] && echo ' · NVIDIA')$([ "$HAS_AMD" -eq 1 ] && echo ' · AMD/ROCm')"
if [ "$HAS_AMD" -eq 1 ] && [ -x ./scripts/detect-gpu.sh ]; then
  say "AMD tip: prefer ${c_b}host Ollama${c_0} for 12B chat + whisper.cpp Vulkan STT (docs/gpu-amd.md)"
fi

# ── 2b. text-interactive wizard (TTY) ────────────────────────────────────────
run_wizard() {
  _echo_tty ""
  _echo_tty "${c_b}┌─ Interactive setup ───────────────────────────────────────┐${c_0}"
  _echo_tty "${c_b}│${c_0} Answer with a number or Y/n. Enter accepts the default.  ${c_b}│${c_0}"
  _echo_tty "${c_b}│${c_0} Flags you already passed are kept and not re-asked.      ${c_b}│${c_0}"
  _echo_tty "${c_b}└───────────────────────────────────────────────────────────┘${c_0}"

  if [ "$FLAG_LLM" -eq 0 ]; then
    ask_menu "Chat LLM backend?" 1 \
      "Ollama in Docker on this host (default — Gemma 4 12B)" \
      "External / host Ollama or OpenAI-compatible URL"
    case "$REPLY" in
      1) LLM=ollama ;;
      2)
        ask_line "LLM base URL (no trailing path)" "http://127.0.0.1:11434"
        LLM="$REPLY"
        if [ "$FLAG_MODEL" -eq 0 ]; then
          ask_line "Model name" "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL"
          MODEL="$REPLY"
          FLAG_MODEL=1
        fi
        ;;
    esac
  fi

  if [ "$FLAG_MODEL" -eq 0 ] && [ "$LLM" = "ollama" ]; then
    local def_model="hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL"
    if confirm "Use default model (${def_model})?" 1; then
      MODEL="$def_model"
    else
      ask_line "Ollama model name" "$def_model"
      MODEL="$REPLY"
    fi
  fi

  if [ "$FLAG_RAG" -eq 0 ]; then
    if confirm "Enable knowledge base / RAG (TurboVec + bge-large-en-v1.5)?" 1; then
      WITH_RAG=1
    else
      WITH_RAG=0
    fi
  fi

  if [ "$FLAG_VOICE" -eq 0 ]; then
    if confirm "Enable voice (whisper.cpp STT + Piper British TTS)?" 1; then
      WITH_VOICE=1
    else
      WITH_VOICE=0
    fi
  fi

  if [ "$FLAG_MEMORY" -eq 0 ]; then
    if confirm "Enable MemPalace (per-user memory + org knowledge graph sidecar)?" 1; then
      WITH_MEMORY=1
    else
      WITH_MEMORY=0
    fi
  fi

  if [ "$FLAG_SERVER" -eq 0 ]; then
    if confirm "Also start a TeamSpeak 6 server container? (skip if you already have TS6)" 0; then
      WITH_SERVER=1
    else
      WITH_SERVER=0
    fi
  fi

  _echo_tty ""
  _echo_tty "${c_b}── Plan ────────────────────────────────────────────────────${c_0}"
  _echo_tty "  LLM:      ${LLM}${MODEL:+  model=${MODEL}}"
  _echo_tty "  RAG:      $([ "$WITH_RAG" -eq 1 ] && echo yes || echo no)"
  _echo_tty "  Memory:   $([ "$WITH_MEMORY" -eq 1 ] && echo yes || echo no)"
  _echo_tty "  Voice:    $([ "$WITH_VOICE" -eq 1 ] && echo yes || echo no)"
  _echo_tty "  TS6 ctr:  $([ "$WITH_SERVER" -eq 1 ] && echo yes || echo no)"
  _echo_tty "  Build:    $([ "$NO_BUILD" -eq 1 ] && echo 'use existing images' || echo 'build images')"
  _echo_tty "${c_b}────────────────────────────────────────────────────────────${c_0}"
  if ! confirm "Proceed with this plan?" 1; then
    die "Aborted by user."
  fi
  ok "Wizard complete"
}

if want_interactive; then
  run_wizard
else
  say "Non-interactive mode (use --interactive for the wizard, or run from a TTY)."
fi

COMPOSE_FILES=(-f docker-compose.yml -f docker-compose.server.yml)

if [ "$LLM" = "auto" ]; then
  LLM="ollama"
fi

LLM_URL=""; PROFILES=("core")
case "$LLM" in
  ollama)
    : "${MODEL:=hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL}"
    LLM_URL="http://ollama:11434"; PROFILES+=("ollama")
    say "LLM backend: ${c_b}Ollama${c_0}, model ${MODEL}" ;;
  http://*|https://*)
    LLM_URL="$LLM"
    : "${MODEL:=hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL}"
    say "LLM backend: ${c_b}external${c_0} ($LLM_URL), model ${MODEL}"; LLM="external" ;;
  *) die "Invalid --llm '$LLM' (use ollama|http(s)://URL)" ;;
esac

if [ "$WITH_VOICE" -eq 1 ]; then
  PROFILES+=("voice-server")
  : "${STT_BACKEND:=whisper-cpp}"
  : "${STT_MODEL:=medium}"
  if [ "$HAS_AMD" -eq 1 ]; then
    : "${STT_DEVICE:=vulkan}"
    : "${WHISPER_VULKAN:=1}"
    say "Voice: ${c_b}whisper.cpp Vulkan${c_0} (model=${STT_MODEL}) + Piper"
  elif [ "$HAS_NVIDIA" -eq 1 ]; then
    : "${STT_DEVICE:=cuda}"
    say "Voice: ${c_b}whisper.cpp${c_0} (model=${STT_MODEL}) + Piper"
  else
    : "${STT_DEVICE:=cpu}"
    say "Voice: ${c_b}whisper.cpp CPU${c_0} (model=${STT_MODEL}) + Piper"
  fi
fi

[ "$WITH_SERVER" -eq 1 ] && PROFILES+=("server")
if [ "$WITH_RAG" -eq 1 ]; then
  PROFILES+=("rag")
  : "${EMBED_MODEL:=bge-large-en-v1.5}"
  say "RAG: ${c_b}TurboVec${c_0} + embedding model ${EMBED_MODEL}"
fi
if [ "$WITH_MEMORY" -eq 1 ]; then
  PROFILES+=("memory")
  say "Memory: ${c_b}MemPalace bridge${c_0} (enable toggles in Settings after first boot)"
fi

# ── 3. Docker + Compose ──────────────────────────────────────────────────────
if ! have docker; then
  warn "Docker is not installed."
  if confirm "Install Docker now via the official get.docker.com script (needs sudo)?"; then
    curl -fsSL https://get.docker.com | sudo sh || die "Docker install failed."
    sudo systemctl enable --now docker 2>/dev/null || true
    ok "Docker installed."
  else
    die "Docker is required. Install it, then re-run: https://docs.docker.com/engine/install/"
  fi
fi

SUDO=""
if ! docker info >/dev/null 2>&1; then
  if sudo -n docker info >/dev/null 2>&1 || sudo docker info >/dev/null 2>&1; then
    SUDO="sudo"; warn "Using sudo for docker (add yourself to the 'docker' group to avoid this)."
  else
    die "Cannot talk to the Docker daemon. Is it running? (sudo systemctl start docker)"
  fi
fi
dc() { $SUDO docker compose "${COMPOSE_FILES[@]}" "$@"; }
$SUDO docker compose version >/dev/null 2>&1 || die "Docker Compose v2 plugin not found. Install it and re-run."

RUNTIME="docker"
if docker --version 2>/dev/null | grep -qi podman || $SUDO docker info 2>/dev/null | grep -qi podman; then RUNTIME="podman"; fi
ok "Container engine: ${RUNTIME} ($($SUDO docker --version | awk '{print $3}' | tr -d ,))"

# ── 4. .env (create from server template; ensure session secret + vars) ──────
if [ ! -f .env ]; then
  if [ -f .env.example.server ]; then
    cp .env.example.server .env
    ok "Created .env from .env.example.server"
  else
    cp .env.example .env
    ok "Created .env from .env.example"
  fi
fi

# set_env KEY VALUE — safe against &, |, \ in VALUE.
set_env() {
  local k="$1" v="$2"
  local tmp
  tmp="$(mktemp)"
  awk -v key="$k" -v val="$v" '
    BEGIN { done = 0 }
    {
      if (!done && $0 ~ ("^[#[:space:]]*" key "=")) {
        print key "=" val
        done = 1
      } else {
        print $0
      }
    }
    END { if (!done) print key "=" val }
  ' .env > "$tmp" && mv "$tmp" .env
}

if grep -qE '^BOT_SESSION_SECRET=(change-me.*)?$' .env; then
  secret="$( (openssl rand -hex 32 2>/dev/null) || head -c32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  set_env BOT_SESSION_SECRET "$secret"; ok "Generated BOT_SESSION_SECRET"
fi
set_env MONEYPENNY_EDITION "server"
set_env LLM_URL "$LLM_URL"
set_env LLM_MODEL "$MODEL"
set_env COMPOSE_FILE "docker-compose.yml:docker-compose.server.yml"
set_env COMPOSE_PROFILES "$(IFS=,; echo "${PROFILES[*]}")"
if [ "$WITH_RAG" -eq 1 ]; then
  set_env VECTOR_DB_URL "http://turbovec:6333"
  set_env EMBEDDING_MODEL "$EMBED_MODEL"
  if [ "$LLM" = "ollama" ]; then
    set_env EMBEDDING_URL "http://ollama:11434"
  else
    set_env EMBEDDING_URL "$LLM_URL"
  fi
fi
if [ "$WITH_MEMORY" -eq 1 ]; then
  set_env MEMPALACE_URL "http://mempalace-bridge:8090"
fi
if [ "$WITH_VOICE" -eq 1 ]; then
  set_env STT_URL "http://stt-whisper:9000"
  set_env TTS_URL "http://piper-tts:8880"
  set_env STT_MODEL "${STT_MODEL:-medium}"
  set_env STT_DEVICE "${STT_DEVICE:-auto}"
  set_env STT_BACKEND "${STT_BACKEND:-whisper-cpp}"
  set_env WHISPER_VULKAN "${WHISPER_VULKAN:-1}"
  set_env PIPER_VOICE "en_GB-cori-medium"
  set_env PIPER_MODEL "/models/en_GB-cori-medium.onnx"
fi
cur_music="$(grep -E '^MUSIC_DIR=' .env | head -1 | cut -d= -f2- || true)"
if [ -z "$cur_music" ] || [ "$cur_music" = "/mnt/music" ]; then set_env MUSIC_DIR "./music"; fi
ok "Configured .env (LLM=$LLM_URL, model=$MODEL)"

# ── 5. host directories + permissions ────────────────────────────────────────
mkdir -p bot/data music/uploads
if [ "$RUNTIME" = "podman" ] && [ -z "$SUDO" ]; then
  podman unshare chown -R 1000:1000 bot/data 2>/dev/null \
    && ok "bot/data mapped to uid 1000 in the podman user namespace" \
    || warn "podman unshare chown failed — consider using docker-compose.rootless-fix.yml."
elif [ "$(stat -c %u bot/data 2>/dev/null || echo 0)" != "1000" ]; then
  $SUDO chown -R 1000:1000 bot/data 2>/dev/null \
    && ok "bot/data owned by uid 1000" \
    || warn "Could not chown bot/data to 1000:1000 — the bot may fail to write state."
else
  ok "bot/data already owned by uid 1000"
fi
if [ "$RUNTIME" = "podman" ] && [ -z "$SUDO" ]; then
  podman unshare chown -R 1000:1000 music 2>/dev/null \
    && ok "music/ mapped to uid 1000 in the podman user namespace" \
    || warn "podman unshare chown music/ failed — consider using docker-compose.rootless-fix.yml."
elif [ "$(stat -c %u music 2>/dev/null || echo 0)" != "1000" ]; then
  $SUDO chown -R 1000:1000 music 2>/dev/null \
    && ok "music/ owned by uid 1000" \
    || warn "Could not chown music/ to 1000:1000 — file-drop/web uploads may fail."
fi

# ── 6. build + start ─────────────────────────────────────────────────────────
PROFILE_FLAGS=(); for p in "${PROFILES[@]}"; do PROFILE_FLAGS+=(--profile "$p"); done
say "Starting: profiles [${PROFILES[*]}]$([ "$NO_BUILD" -eq 1 ] && echo '' || echo ' (building images — first run is slow)')"
if [ "$NO_BUILD" -eq 1 ]; then
  dc "${PROFILE_FLAGS[@]}" up -d
else
  dc "${PROFILE_FLAGS[@]}" up -d --build
fi
ok "Containers up."

# ── 7. pull Ollama models (when running containerized Ollama) ────────────────
if [ "$LLM" = "ollama" ]; then
  say "Pulling Ollama model '${MODEL}'…"
  for i in 1 2 3 4 5; do
    dc exec -T ollama ollama --version >/dev/null 2>&1 && break
    sleep 3
  done
  if dc exec -T ollama ollama pull "$MODEL"; then
    ok "Model '${MODEL}' ready."
  else
    warn "Model pull didn't complete. Finish it later with:"
    warn "  docker compose --profile ollama exec ollama ollama pull $MODEL"
  fi
  if [ "$WITH_RAG" -eq 1 ]; then
    say "Pulling embedding model '${EMBED_MODEL}'…"
    dc exec -T ollama ollama pull "$EMBED_MODEL" && ok "Embedding model ready." \
      || warn "Pull later: docker compose --profile ollama exec ollama ollama pull $EMBED_MODEL"
  fi
elif [ "$WITH_RAG" -eq 1 ]; then
  say "Using external LLM (${LLM_URL}) — ensure '${EMBED_MODEL}' is pulled there (e.g. ollama pull ${EMBED_MODEL})."
fi

# ── 8. done ──────────────────────────────────────────────────────────────────
echo
echo "${c_g}${c_b}Moneypenny is up.${c_0}"
echo "  ${c_b}Web UI:${c_0} http://localhost:3000   ${c_d}(localhost-only by default)${c_0}"
echo "  ${c_d}First run: open the UI, create the admin account, add your TS6 server + a bot.${c_0}"
if [ "$HAS_AMD" -eq 1 ]; then
  echo "  ${c_d}AMD: host Ollama for chat; ./scripts/download-whisper-ggml.sh; docs/gpu-amd.md${c_0}"
  echo "  ${c_d}31B analyst: ./scripts/check-analyst-vram.sh then Settings toggle (off by default).${c_0}"
fi
if [ "$WITH_VOICE" -eq 1 ]; then
  echo "  ${c_d}Voice: Settings → voice + textWakeFallback; whisper.cpp STT + Piper TTS (docs/voice-backends.md).${c_0}"
  echo "  ${c_d}STT models: ./scripts/download-whisper-ggml.sh medium${c_0}"
fi
if [ "$WITH_MEMORY" -eq 1 ]; then
  echo "  ${c_d}Memory: Settings → Per-user memory + MemPalace + Org KG; URL ${MEMPALACE_URL:-http://mempalace-bridge:8090} (docs/memory.md).${c_0}"
fi
echo
echo "  ${c_d}Logs:${c_0}    docker compose ${COMPOSE_FILES[*]} ${PROFILE_FLAGS[*]} logs -f bot"
echo "  ${c_d}Stop:${c_0}    docker compose ${COMPOSE_FILES[*]} ${PROFILE_FLAGS[*]} down"
