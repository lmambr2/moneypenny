## Summary
Closes #<!-- issue number -->

<!-- Brief summary of what changed and why -->

## Changed Files (`git diff --stat`)
```text
<!-- Paste `git diff --stat` output here -->
```

## Verification Gate
- [ ] `./scripts/ci-validate.sh` passes 100% locally (`cargo clippy -D warnings`, `cargo test`, `ruff check`, `pytest`, `bash -n`)
- [ ] Added or updated unit tests covering happy path and failure/fallback behavior

## Policy & Architecture Checklist
- [ ] English-only source: No Chinese platforms, APIs, or user-facing strings in `media/src/` or `app/src/` (`test_english_only_source_policy` passes)
- [ ] Parameterized SQL: Zero dynamic SQL f-strings (`json_each(?)` used for `IN` filters)
- [ ] Fail-open NPU behavior: Zero subprocesses for STT/TTS/NPU; `hailo-usb-hub` timeouts or outages degrade cleanly without crashing `moneypenny-app`, stalling `DuplexVoiceEngine`, or breaking `rag.py`
- [ ] Secrets & security: No secrets stored in SQLite or returned over HTTP (`config.py::Secrets` remains systemd-only); canonical path containment and SSRF checks preserved
- [ ] Zero Node/CDN: No Node/TypeScript/npm toolchains or external CDN assets added
- [ ] No live corpus: No real org doctrine or runtime skills committed (`data/doctrine/` and `data/skills/` remain gitignored)
- [ ] Scope discipline: Rust `media/` untouched (or explicitly scoped in the linked issue)
