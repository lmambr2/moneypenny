# Moneypenny v2 — System Design

## 1. Design Principles

1. **Right tool per boundary:** Real-time UDP voice, `libopus` codec state, 20 ms paced 2-bus PCM mixing, dual-deck crossfades, and `ffmpeg` I/O belong in a slim Rust binary (`moneypenny-media`). Business logic, AI/RAG pipelines, voice orchestration, Ops Scribe, Star Citizen economy, MCP, and the operator console belong in Python 3.12+ (`moneypenny-app`).
2. **Deterministic transport supremacy:** *"Never put the model between a user and skip."* Chat and voice transport commands dispatch deterministically through `CommandRouter`. LLM tool calls (`execute_bot_command`) go through `BrainDisposer` and the exact same `RightsEvaluator`.
3. **Default-deny security & strict secret separation:** Secrets live exclusively in `systemd` `EnvironmentFile` (`0600`) or `LoadCredential` — never in SQLite, never in JSON files, never rendered in HTTP responses. Mutable settings live in a typed Pydantic v2 `settings` table in SQLite with live hot-reload.
4. **Zero-bloat operational footprint:** Strictly 2 toolchains (Rust + Python via `uv`), zero Node/TypeScript/npm, zero `podman-compose`, and one SQLite database (`moneypenny.db`) serving operational state + hybrid `FTS5`/vector RAG & memory.

---

## 2. Process & Priority-Split IPC Boundary

`moneypenny-media` binds a mode-`0600` Unix Domain Socket at `$XDG_RUNTIME_DIR/moneypenny/media.sock`.
Outbound frames use a **priority `biased` dual-queue writer** (`ctrl_tx` bounded `512` drained ahead of lossy `voice_tx` bounded `256`), and Python's `MediaIpcClient` dispatches events via non-blocking tasks so re-entrant RPCs (`list_clients`, `send_chat`) inside event callbacks never deadlock.

All frames use `[u32 BE length][u8 frame_type][payload]` (1 MiB cap):
- **`0x01` Control JSON**: TS chat/poke/presence events, WebQuery client/channel/server-group listings, playback commands (`play` w/ `crossfade_ms`, `pause`, `resume`, `seek`, `stop`, `set_volume`, `set_duck`, `flush_voice`, `set_hud`, `set_icecast`, `set_audio_tee`, `set_nickname`, `set_whisper_target`), and `Hello`/`Status` snapshots.
- **`0x02` RX Voice PCM (Rust -> Python)**: `[i32 BE speaker_clid][u8 dtx][16 kHz mono s16le PCM]`, decoded via per-speaker `HashMap<i32, SpeakerState>` (`NativeOpus`) so concurrent speakers never corrupt decoder state.
- **`0x03` TX Voice PCM (Python -> Rust)**: `[u32 BE utterance_id][u8 channels][u32 BE sample_rate][s16le PCM]`, resampled in Rust to 48 kHz stereo and mixed onto **Bus B** while **Bus A (Music)** smoothly cosine-ducks over 120 ms.
- **`0x04` TX Voice End (Python -> Rust)**: `[u32 BE utterance_id]` pads trailing partial samples so final syllables play cleanly.
- **`0x05` Mix PCM Tee (Rust -> Python)**: Post-limiter 48 kHz stereo `s16le` frames (`3840` bytes / 20 ms), enabled on-demand only while an operator is listening to `/api/audio/stream`.

If `moneypenny-app` restarts, `moneypenny-media` stays live on TeamSpeak and activates fail-open emergency transport commands (`!stop`, `!pause`, `!resume`, `!vol`).

---

## 3. Single SQLite Hybrid Search (`FTS5` + `Float16VectorCache` RRF)

Doctrine chunks, personal memories (`user_memory`), and temporal knowledge graph facts (`kg_facts`) live in `moneypenny.db` with synchronized `FTS5` virtual tables (`porter unicode61`), temporal validity windows (`valid_from` / `valid_until`), and unit-normalized `embedding BLOB`s cached in memory as contiguous `float16` matrices (`Float16VectorCache`):

1. Caller identity is evaluated via `RightsEvaluator.allowed_classifications(identity)` **before** querying SQLite.
2. BM25 (`FTS5`) and vectorized matrix cosine similarity execute strictly over allowed, temporally valid rows (`WHERE classification IN (SELECT value FROM json_each(?))`).
3. Rankings merge via Reciprocal Rank Fusion (`1 / (k + rank)`), with optional cross-encoder reranking via `/rerank`.

---

## 4. Pluggable VoiceEngine (Streaming Cascaded + Full-Duplex WebSocket)

All RX/TX voice traffic runs through `VoiceEngine` (`app/src/moneypenny/voice.py`):

- **`CascadedVoiceEngine`:** Per-speaker 512-sample rolling buffer into ONNX Silero VAD -> persistent HTTP call to resident GPU `whisper-server` (`ggml-large-v3-turbo.bin` on Vulkan `renderD129`) -> wake-word & command-shape guard + passive `OpsScribe` tap -> deterministic command OR SSE-streamed LLM tokens split on sentence boundaries directly into resident `PiperVoice` (~450 ms first audio) -> Rust Mixer Bus B.
- **`DuplexVoiceEngine` & `DuplexServer`:** Zero-dependency RFC 6455 WebSocket S2S client and companion local server (`moneypenny serve-duplex`, `duplex_server.py`) streaming 16 kHz RX PCM frames, piping returned PCM into Bus B, triggering `<200 ms` speech-onset barge-in (`flush_voice` / `response.cancel`), and bridging model tool calls through `BrainDisposer`.

---

## 5. Operator Console & MCP

Served directly from FastAPI (`127.0.0.1:3000`) using Jinja2 + 108 KB of vendored static HTMX 2.0.4, SSE 2.2.2, and Alpine.js 3.14.8 (zero CDN, zero frontend build step). Includes `/api/audio/stream` live browser audio monitoring, `/history` (playback history + LRCLIB lyrics), `/harness` (dry-run AI/RAG prompt tester), multipart uploads (audio, Markdown doctrine, SC terminal OCR screenshots), YouTube search/save, Tidal HiFi search & OAuth device login (`0600` `.tidal-session.json`), track tag editor, radio profile selector, work order completion/clearing, `!crew` wing planning, admin password reset, full hot-reload settings/rights editors, and a 37-tool `/mcp` JSON-RPC 2.0 server (`initialize`, `ping`, `notifications/*`, `tools/list`, `tools/call`).
