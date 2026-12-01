#!/usr/bin/env bash
# Local CI verification matching .github/workflows/ci.yml for Moneypenny v2.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "==> [1/4] Rust clippy (-D warnings) & tests (media/)"
cargo clippy --manifest-path media/Cargo.toml --all-targets -- -D warnings
cargo test --manifest-path media/Cargo.toml -p tsclient-rs
cargo test --manifest-path media/Cargo.toml
cargo build --manifest-path media/Cargo.toml

echo "==> [2/4] Python ruff lint (app/)"
uv run --project app ruff check app/src app/tests

echo "==> [3/4] Python pytest suite + live Rust IPC + English-only policy (app/)"
uv run --project app pytest -v app/tests

echo "==> [4/4] Shell syntax check"
bash -n deploy/deploy-server.sh scripts/*.sh

echo "OK: all Moneypenny v2 checks passed."