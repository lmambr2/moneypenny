#!/usr/bin/env bash
# Build native resident `whisper-server` from whisper.cpp (auto-detecting CUDA, Vulkan, or CPU).
#
# Usage:
#   ./scripts/build-whisper-server.sh                         # auto-detect backend, build to ~/.local/share/moneypenny/whisper.cpp
#   ./scripts/build-whisper-server.sh --backend vulkan        # force Vulkan (AMD / Intel / cross-vendor GPU)
#   ./scripts/build-whisper-server.sh --backend cuda          # force CUDA (NVIDIA GPU)
#   ./scripts/build-whisper-server.sh --backend cpu           # CPU-only build
#   ./scripts/build-whisper-server.sh --tag v1.7.4 --src-dir ~/.local/share/moneypenny/whisper.cpp
set -euo pipefail

BACKEND="${WHISPER_BACKEND:-auto}"
WHISPER_CPP_TAG="${WHISPER_CPP_TAG:-v1.7.4}"
WHISPER_SRC_DIR="${WHISPER_SRC_DIR:-$HOME/.local/share/moneypenny/whisper.cpp}"

usage() {
  sed -n '2,9p' "${BASH_SOURCE[0]}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend)
      shift
      [[ $# -gt 0 ]] || { echo "build-whisper-server: --backend requires an argument" >&2; exit 1; }
      BACKEND="$1"
      ;;
    --tag)
      shift
      [[ $# -gt 0 ]] || { echo "build-whisper-server: --tag requires an argument" >&2; exit 1; }
      WHISPER_CPP_TAG="$1"
      ;;
    --src-dir)
      shift
      [[ $# -gt 0 ]] || { echo "build-whisper-server: --src-dir requires an argument" >&2; exit 1; }
      WHISPER_SRC_DIR="$1"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "build-whisper-server: unknown argument: $1" >&2
      exit 1
      ;;
  esac
  shift
done

for cmd in git cmake; do
  command -v "$cmd" >/dev/null 2>&1 || {
    echo "build-whisper-server: missing required build tool '$cmd'" >&2
    exit 1
  }
done

if [[ "$BACKEND" == "auto" ]]; then
  if command -v nvcc >/dev/null 2>&1; then
    BACKEND="cuda"
  elif command -v glslc >/dev/null 2>&1 && { [[ -f /usr/include/vulkan/vulkan.h ]] || pkg-config --exists vulkan 2>/dev/null; }; then
    BACKEND="vulkan"
  else
    BACKEND="cpu"
    echo "NOTICE: No CUDA toolkit (nvcc) or Vulkan dev headers+glslc found; defaulting to CPU build."
    echo "        For GPU acceleration, install Vulkan headers + glslc (or CUDA toolkit) and re-run with --backend vulkan|cuda."
  fi
fi

CMAKE_GPU_ARGS=()
case "$BACKEND" in
  vulkan)
    CMAKE_GPU_ARGS+=("-DGGML_VULKAN=1")
    ;;
  cuda)
    CMAKE_GPU_ARGS+=("-DGGML_CUDA=1")
    ;;
  cpu)
    ;;
  *)
    echo "build-whisper-server: invalid backend '$BACKEND' (expected auto|vulkan|cuda|cpu)" >&2
    exit 1
    ;;
esac

mkdir -p "$(dirname "$WHISPER_SRC_DIR")"
if [[ ! -d "$WHISPER_SRC_DIR/.git" ]]; then
  echo "==> Cloning ggml-org/whisper.cpp (${WHISPER_CPP_TAG}) into $WHISPER_SRC_DIR"
  git clone --depth 1 --branch "$WHISPER_CPP_TAG" https://github.com/ggml-org/whisper.cpp.git "$WHISPER_SRC_DIR"
else
  echo "==> Updating existing checkout at $WHISPER_SRC_DIR (${WHISPER_CPP_TAG})"
  git -C "$WHISPER_SRC_DIR" fetch --depth 1 origin tag "$WHISPER_CPP_TAG"
  git -C "$WHISPER_SRC_DIR" checkout "$WHISPER_CPP_TAG"
fi

echo "==> Configuring whisper-server (${BACKEND})"
cmake -B "$WHISPER_SRC_DIR/build" -S "$WHISPER_SRC_DIR" \
  -DCMAKE_BUILD_TYPE=Release \
  "${CMAKE_GPU_ARGS[@]}" \
  -DWHISPER_BUILD_EXAMPLES=ON \
  -DWHISPER_BUILD_SERVER=ON \
  -DWHISPER_BUILD_TESTS=OFF

echo "==> Building whisper-server"
cmake --build "$WHISPER_SRC_DIR/build" --target whisper-server -j"$(nproc)"

BIN_PATH="$WHISPER_SRC_DIR/build/bin/whisper-server"
[[ -x "$BIN_PATH" ]] || {
  echo "build-whisper-server: expected binary missing at $BIN_PATH" >&2
  exit 1
}

echo "OK: built native whisper-server ($BACKEND) at $BIN_PATH"
echo "    Install user unit with: ./deploy/deploy-server.sh --with-native-stt"
