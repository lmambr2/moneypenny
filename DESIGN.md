# Moneypenny v2 — System Design

## 1. Design Principles

1. **Right tool per boundary:** Real-time UDP voice, libopus codec state, 20 ms paced 2-bus PCM mixing, and `ffmpeg` I/O belong in a slim Rust binary (`moneypenny-media`). Business logic, AI/RAG pipelines, voice orchestration, Star Citizen economy, MCP, and the operator console belong in Python 3.12+ (`moneypenny-app`).
2. **Deterministic transport supremacy:** *"Never put the model between a user and skip."* Chat and voice transport commands dispatch deterministically through `CommandRouter`. LLM tool calls go through `BrainDisposer` and the exact same `RightsEvaluator`.
3. **Default-deny security & strict secret separation:** Secrets live exclusively in `systemd` `EnvironmentFile` (`0600`) or `LoadCredential` — never in SQLite, never in JSON files, never rendered in HTTP responses. Mutable settings live in a typed Pydantic v2 `settings` table in SQLite.
4. **Zero-bloat operational footprint:** Strictly 2 toolchains (Rust + Python via `uv`), zero Node/TypeScript/npm, zero `podman-compose`, and one SQLite database (`moneypenny.db`) serving operational state + hybrid `FTS5`/vector RAG & memory.

---

## 2. Process & IPC Boundary

`moneypenny-media` binds a mode-`0600` Unix Domain Socket at `$XDG_RUNTIME_DIR/moneypenny/media.sock`.
All frames use `[u32 BE length][u8 frame_type][payload]` (1 MiB cap):

- **`0x01` Control JSON**: TS chat/poke/presence events, WebQuery client/channel listings, playback commands (`play`, `pause`, `resume`, `seek`, `stop`, `set_volume`, `set_duck`, `flush_voice`), and `Hello`/`Status` snapshots.
- **`0x02` RX Voice PCM (Rust → Python)**: `[i32 BE speaker_clid][u8 dtx][16 kHz mono s16le PCM]`, decoded via per-speaker `HashMap<i32, SpeakerState>` (`NativeOpus`) so concurrent speakers never corrupt decoder state.
- **`0x03` TX Voice PCM (Python → Rust)**: `[u32 BE utterance_id][u8 channels][u32 BE sample_rate][s16le PCM]`, resampled in Rust to 48 kHz stereo and mixed onto **Bus B** while **Bus A (Music)** smoothly cosine-ducks over 120 ms (6 frames).
- **`0x04` TX Voice End (Python → Rust)**: `[u32 BE utterance_id]` pads trailing partial samples so final syllables play cleanly.

If `moneypenny-app` restarts, `moneypenny-media` stays live on TeamSpeak and activates fail-open emergency transport commands (`!stop`, `!pause`, `!resume`, `!vol`).

---

## 3. Single SQLite Hybrid Search (`FTS5` + Dense Cosine RRF)

Doctrine chunks, personal memories (`user_memory`), and temporal knowledge graph facts (`kg_facts`) live in `moneypenny.db` with synchronized `FTS5` virtual tables (`porter unicode61`) and unit-normalized float32 `embedding BLOB`s:

1. Caller identity is evaluated via `RightsEvaluator.allowed_classifications(identity)` **before** querying SQLite.
2. BM25 (`FTS5`) and vectorized NumPy cosine similarity execute strictly over allowed rows (`WHERE classification IN (SELECT value FROM json_each(?))`), eliminating any risk of restricted chunks influencing scoring.
3. Rankings merge via Reciprocal Rank Fusion (`1 / (k + rank)`), with optional cross-encoder reranking via `llama-server`'s `/rerank` endpoint.

---

## 4. Pluggable VoiceEngine (Cascaded Today, Model-Agnostic Full-Duplex Ready)

All RX/TX voice traffic runs through the `VoiceEngine` protocol (`app/src/moneypenny/voice.py`):

- **`CascadedVoiceEngine`:** Per-speaker ONNX Silero VAD (with calibrated RMS fallback) → persistent HTTP call to resident GPU `whisper-server` (Vulkan Quadlet on `renderD129`) → wake-word & command-shape guard (rejects bare `"play"` and mid-banter verbs) → deterministic command OR streaming LLM sentence-by-sentence into resident in-process `PiperVoice` (~30 ms first audio byte, zero subprocesses) → Rust Mixer Bus B.
- **`DuplexVoiceEngine`:** Bidirectional PCM hook streaming 16 kHz RX PCM to any future AMD-compatible full-duplex S2S server and piping returned PCM directly into Bus B with instant barge-in `flush_voice()`.

---

## 5. Operator Console (Zero-Node, Air-Gapped)

Served directly from FastAPI (`127.0.0.1:3000`) using Jinja2 + 108 KB of vendored static HTMX 2.0.4, HTMX SSE extension 2.2.2, and Alpine.js 3.14.8 (zero CDN calls, zero frontend build step). Uses Argon2id passwords (transparently upgrading migrated v1 bcrypt hashes on login), HttpOnly `SameSite=Lax` session cookies, mandatory CSRF tokens on all mutations, exact Web↔TS nickname linking, and Server-Sent Events (`/events`) for live playback and activity telemetry.
