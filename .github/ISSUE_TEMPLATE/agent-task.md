---
name: Agent-Ready Task
about: Scoped, non-overlapping task formatted for human contributors and coding agents
title: "[Phase X] Short imperative title"
labels: agent-ready
assignees: ''
---

## Context
- Read `AGENTS.md` and `docs/neuralsplice-hailo-domain-profiles.md` before starting.
- Brief summary of what this task unlocks or fixes:

## Scope (Target Files)
List the exact files this task owns to avoid merge conflicts with parallel work:
- `app/src/moneypenny/...`
- `app/tests/...`

## Tasks
- [ ] Task 1
- [ ] Task 2
- [ ] Add/update unit tests covering happy path and failure/fallback behavior

## Constraints
- [ ] Do NOT touch Rust `media/` (remove this box if this is explicitly a `media/` task)
- [ ] English-only source (`media/src/`, `app/src/`) — no Chinese platforms, APIs, or user-facing strings
- [ ] Strictly parameterized SQL (no f-string SQL; use `json_each(?)` for `IN` filters)
- [ ] Never store secrets in SQLite or return them over HTTP (`config.py::Secrets` is systemd-only)
- [ ] Zero subprocesses for STT/TTS/NPU; all NPU calls must fail open
- [ ] Zero Node/TypeScript/npm/CDN additions

## Verification Gate
Run from repo root before opening a PR:
```bash
./scripts/ci-validate.sh
```
