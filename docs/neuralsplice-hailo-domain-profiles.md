# Moneypenny v2 — NeuralSplice, Hailo-10H & Domain Profiles Plan

**Scope:** `app/src/moneypenny/`, `deploy/systemd/`, `deploy/deploy-server.sh`, `app/tests/`  
**Rust `media/` Impact:** Zero. Existing UDS IPC (`media.sock`), `SpeakerDecoderPool`, and 2-bus mixer already handle both `CascadedVoiceEngine` and `DuplexVoiceEngine`.  
**CI Gate:** `./scripts/ci-validate.sh` (English-only source, `cargo clippy -D warnings`, `ruff check`, `pytest`, parameterized SQL, canonical path containment, SSRF guard).

---

## 1. Owner-by-Owner Integration Map

| Existing Owner | Role in New Stack | Exact Delta Required |
| :--- | :--- | :--- |
| **`config.py` (`AppSettings`)** | Single source of truth (SQLite `settings` table, hot-reload; no `config.json`/`.toml`) | Add typed settings: `runtime_tier`, `active_profiles`, `npu_enabled`, `npu_hub_url`, `npu_timeout_s`, `vision_triage_enabled`, `vision_vlm_model`, `duplex_audit_tap_enabled`. Secrets stay strictly in `systemd` `EnvironmentFile`/`LoadCredential`. |
| **`profiles/` (new)** | Built-in pure Python/Pydantic domain packs | Define `star_citizen`, `valheim`, and `dev_solo` profiles (`BaseOCRResult` with `extra="forbid"`, nullable occluded fields, persona fragments, MCP/command groups, CLIP triage routes & drop labels). Duplicate `vision_routes` keys across active profiles must raise `ValueError`. |
| **`brain.py` & `ocr.py`** | OpenAI `/v1` client + `vision_extract_json` | Point `llm_base_url` at NeuralSplice (`http://127.0.0.1:18092/v1`) fronting Strata on RDNA 4. Add Stage-1 Hailo `/v1/vision/scene` pre-filter ahead of `vision_extract_json()` (bypassed when `vision_triage_enabled=False` or `forced_label` is passed). Keep Stage-2 VLM completely model-agnostic. |
| **`rag.py`** | Hybrid `FTS5` + `Float16VectorCache` + `/rerank` | Point `/rerank` at `hailo-usb-hub` (`http://127.0.0.1:18095/v1/rerank`, ~12.6 ms TinyCLIP + `rerank_fusion.hef`). On `httpx.HTTPError` or timeout, degrade silently to local RRF ranking. |
| **`voice.py`** | `CascadedVoiceEngine` + `DuplexVoiceEngine` | **Cascaded (`solo_legacy` / `hybrid_npu`):** Target `hailo-usb-hub` `/v1/audio/transcriptions` or native `moneypenny-whisper.service`.<br>**Duplex (`org_full` / PersonaPlex on RDNA 4):** Add optional non-blocking `_audit_tap()` teeing finalized RX PCM to `WhisperServerClient` for `OpsScribe` AARs. Tool calls stay on the duplex socket `tool_call` path so `BrainDisposer` runs once and the model still receives `tool_result`. Must swallow `httpx.HTTPError` so `<200 ms` barge-in never stalls. |
| **`control.py` & `mcp_server.py`** | Commands & 30-tool `/mcp` | Gate domain command routers and MCP tool registration by `MergedProfileContext.command_groups` and `mcp_tool_groups`. NeuralSplice's `NpuToolSetPruner` trims the active MCP set per turn—**strictly after `NpuTurnCompactor`**. |
| **`web/`** | Loopback HTMX + Alpine Operator Console | Expose `runtime_tier`, `active_profiles` toggles, `npu_hub_url`, and live Hailo-10H `/metrics` health badge in Settings (zero Node/CDN). |
| **`deploy/`** | Hardened user `systemd` units + `deploy-server.sh` | Add optional `hailo-usb-hub.service` and `neuralsplice.service` templates + `--with-hailo-hub` / `--with-neuralsplice` flags in `deploy-server.sh`. Use `Wants=` (never `Requires=`) in `moneypenny-app.service`. |

---

## 2. Scalable Deployment Tiers (`AppSettings.runtime_tier`)

| Layer | `solo_legacy` | `hybrid_npu` | `org_full` (`bigboi` RDNA 4 + Hailo-10H) |
| :--- | :--- | :--- | :--- |
| **Voice (`voice.py`)** | `CascadedVoiceEngine`: Silero VAD → `moneypenny-whisper.service` (or CPU) → `PiperVoice` Bus B | `CascadedVoiceEngine` backed by Hailo-10H Whisper + `PiperVoice` | `DuplexVoiceEngine` (PersonaPlex on RDNA 4) + async Hailo-10H Whisper audit tap |
| **LLM (`brain.py`)** | Direct `llama-server` or `Ollama` | NeuralSplice (`:18092`) → Strata over Tailscale | NeuralSplice (`:18092`) → Strata on RDNA 4 (0-ULP parity) |
| **NPU (`hailo-usb-hub`)** | Disabled (`npu_enabled = False`) | Enabled (2.5 W always-on): Shield, Cache, Compactor, Pruner, Reranker, Whisper | Enabled (all 11 subsystems, 15 resident models, 0 GB GPU VRAM) |
| **Vision OCR (`ocr.py`)** | Direct `vision_extract_json` (`vision_triage_enabled = False`, explicit `forced_label`) | Hailo-10H `/v1/vision/scene` triage → queues valid shots for desktop VLM | Hailo-10H `/v1/vision/scene` (~56 ms) → model-agnostic GPU VLM |

---

## 3. Hard Pipeline Invariants

1. **Strict NPU Middleware Order:** `prompt_shield_v2` → `semantic_cache_2stage` → `NpuTurnCompactor` → `NpuToolSetPruner` → `NpuEgressShield` (SSE). Turn compaction must always run before MCP tool pruning.
2. **Zero Subprocesses:** All NPU/STT calls use persistent `httpx.AsyncClient` pools to `hailo-usb-hub` (`:18095`) or `moneypenny-whisper.service`.
3. **Fail-Open NPU Degradation:** Stopping or resetting `hailo-usb-hub.service` must never crash `moneypenny-app.service`, drop `DuplexVoiceEngine` audio, or break `rag.py` retrieval.
4. **No Dense OCR on Hailo-10H:** Hailo-10H handles Stage-1 triage only; dense UI/document OCR runs on the configured GPU VLM.

---

## 4. Phased Implementation Checklist

### Phase 1: `AppSettings` + Profile Registry (`config.py`, `profiles/`, `control.py`, `mcp_server.py`)
- [x] Add new fields to `AppSettings` + SQLite migration in `db/`.
- [x] Create `app/src/moneypenny/profiles/` (`base.py`, `star_citizen.py`, `valheim.py`, `dev_solo.py`, `__init__.py`).
- [x] Gate `economy.py`, `valheim.py`, and `mcp_server.py` on `active_profiles`.
- [x] Add `app/tests/test_profiles.py` and pass `./scripts/ci-validate.sh`.

### Phase 2: Two-Stage Model-Agnostic Vision OCR (`ocr.py`, `brain.py`)
- [x] Add Stage-1 `/v1/vision/scene` client call to `hailo-usb-hub` (with timeout + graceful `triage_error`).
- [x] Wire matched labels into `brain.py::vision_extract_json()` using active profile Pydantic JSON schemas and `AppSettings.vision_vlm_model`.
- [x] Support `solo_legacy` bypass (`vision_triage_enabled = False` + explicit `forced_label`).
- [x] Add `app/tests/test_vision_router.py` and pass `./scripts/ci-validate.sh`.

### Phase 3: Hailo Whisper + Duplex Audit Tap + Reranker (`voice.py`, `rag.py`)
- [ ] Verify `WhisperServerClient` targets `hailo-usb-hub` `/v1/audio/transcriptions` cleanly.
- [ ] Add optional non-blocking `_audit_tap()` to `DuplexVoiceEngine` (swallowing `httpx.HTTPError`) feeding `OpsScribe` and `BrainDisposer`.
- [ ] Wire `rag.py` `/rerank` to `npu_hub_url/v1/rerank` with silent fallback to local RRF.
- [ ] Add `app/tests/test_voice_npu.py` and `app/tests/test_rag_rerank.py`; pass `./scripts/ci-validate.sh`.

### Phase 4: Operator Console & `deploy/` (`web/`, `deploy/`)
- [ ] Add `runtime_tier`, `active_profiles`, and NPU settings + `/metrics` health badge to `app/src/moneypenny/web/`.
- [ ] Add `deploy/systemd/hailo-usb-hub.service` and `deploy/systemd/neuralsplice.service` (`Wants=` in `moneypenny-app.service`).
- [ ] Add `--with-hailo-hub` and `--with-neuralsplice` flags to `deploy/deploy-server.sh`.
- [ ] Run `./scripts/ci-validate.sh` and confirm 100% pass.
