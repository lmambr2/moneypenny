#!/usr/bin/env bash
# Build source release tarball for Moneypenny (x86_64 server stack).
#
#   ./scripts/package-release.sh
#   ./scripts/package-release.sh --version 1.0.0
#   ./scripts/package-release.sh --dry-run
#
# Writes dist/release/moneypenny-server-<ver>.tar.gz + SHA256SUMS.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VERSION=""
DRY_RUN=0
OUT_DIR="${ROOT}/dist/release"

usage() {
  cat <<'EOF'
Usage: ./scripts/package-release.sh [options]
  --version <ver>   Version string (default: git describe)
  --out <dir>       Output directory (default: dist/release)
  --dry-run         Validate compose + list files; no tarball
  -h, --help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --edition)
      case "${2:?}" in server) ;; *) echo "Only server edition is supported" >&2; exit 1 ;; esac
      shift ;;
    --version) VERSION="${2:?}"; shift ;;
    --out) OUT_DIR="${2:?}"; shift ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 1 ;;
  esac
  shift
done

if [ -z "$VERSION" ]; then
  if git describe --tags --always --dirty 2>/dev/null | grep -q .; then
    VERSION="$(git describe --tags --always --dirty 2>/dev/null)"
  else
    VERSION="0.0.0-dev"
  fi
fi
VERSION_SAFE="$(echo "$VERSION" | tr '/ ' '--')"

echo "==> Moneypenny package-release  version=${VERSION}"

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "    compose config: docker-compose.yml + docker-compose.server.yml"
  docker compose -f docker-compose.yml -f docker-compose.server.yml config >/dev/null
else
  echo "    (docker compose v2 missing — skip config check)"
fi

need=(
  docker-compose.yml
  docker-compose.server.yml
  docker-compose.rootless-fix.yml
  .env.example
  .env.example.server
  install.sh
  RELEASES.md
  DESIGN.md
  ROADMAP.md
  README.md
  crates/Cargo.toml
  crates/Dockerfile
  bot/web/package.json
)
for f in "${need[@]}"; do
  [ -e "$f" ] || { echo "missing required file: $f" >&2; exit 1; }
done
echo "==> Required files present"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "==> dry-run OK (no tarball written)"
  exit 0
fi

mkdir -p "$OUT_DIR"
SUMS="${OUT_DIR}/SHA256SUMS"
: >"$SUMS"

STAGE_ROOT="${OUT_DIR}/.stage"
rm -rf "$STAGE_ROOT"
mkdir -p "$STAGE_ROOT"

name="moneypenny-server-${VERSION_SAFE}"
stage="${STAGE_ROOT}/${name}"
echo "==> Staging ${name}"
mkdir -p "$stage"

if command -v rsync >/dev/null 2>&1; then
  rsync -a \
    --exclude='.git/' \
    --exclude='crates/target/' \
    --exclude='node_modules/' \
    --exclude='bot/node_modules/' \
    --exclude='bot/web/node_modules/' \
    --exclude='bot/dist/' \
    --exclude='bot/web/dist/' \
    --exclude='bot/data/' \
    --exclude='.env' \
    --exclude='dist/' \
    --exclude='models/' \
    --exclude='**/__pycache__/' \
    --exclude='*.pyc' \
    --exclude='**/.venv/' \
    --exclude='.venv/' \
    --exclude='**/*.gguf' \
    --exclude='**/*.onnx' \
    ./ "${stage}/"
else
  tar -cf - \
    --exclude='./.git' \
    --exclude='./crates/target' \
    --exclude='./node_modules' \
    --exclude='./bot/node_modules' \
    --exclude='./bot/web/node_modules' \
    --exclude='./bot/dist' \
    --exclude='./bot/web/dist' \
    --exclude='./bot/data' \
    --exclude='./.env' \
    --exclude='./dist' \
    --exclude='./models' \
    --exclude='./.venv' \
    --exclude='__pycache__' \
    . | tar -xf - -C "${stage}"
fi

mkdir -p "${stage}/bot/data" "${stage}/music/uploads"
cp "${stage}/.env.example.server" "${stage}/.env.example.ACTIVE"
(cd "${stage}" && find . -type f | sort) >"${OUT_DIR}/MANIFEST-server.txt"

tarball="${OUT_DIR}/${name}.tar.gz"
echo "==> Writing ${tarball}"
tar -C "$STAGE_ROOT" -czf "$tarball" "$name"
if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUT_DIR" && sha256sum "$(basename "$tarball")") >>"$SUMS"
elif command -v shasum >/dev/null 2>&1; then
  (cd "$OUT_DIR" && shasum -a 256 "$(basename "$tarball")") >>"$SUMS"
fi
ls -lh "$tarball"
rm -rf "$STAGE_ROOT"

echo
echo "==> Done. Artifacts in ${OUT_DIR}"
cat "$SUMS"
