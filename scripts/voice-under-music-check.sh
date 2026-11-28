#!/usr/bin/env bash
# V1 under-music smoke — pure watchword/duck path (no live TS).
# Runs Rust mp-voice under-music unit tests.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
echo "Voice under-music check (V1/H4)…"
cargo test --manifest-path "$ROOT/crates/Cargo.toml" -p mp-voice under_music
echo "OK — progressive text wake + armed follow-up + smoke suite"
