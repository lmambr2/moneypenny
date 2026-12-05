# Doctrine RAG, Ops Scribe & Voice Pipeline

## 1. Hybrid Doctrine RAG & Temporal Memory

All retrieval runs inside `moneypenny.db` (zero external vector DB containers):
- **Markdown Frontmatter:** Place `.md` files in `DOCTRINE_DIR` (gitignored `data/doctrine/`), upload via **Doctrine -> Upload Markdown File**, or drop into `TS6_FILES_DIR` (watched instantaneously via Linux `inotify`):
  ```markdown
  ---
  title: Fleet Jump SOP
  classification: org
  tags: [sop, fleet]
  valid_from: 2026-01-01
  valid_until: 2027-01-01
  ---
  ```
- **Temporal Validity & `!forget`:** Expired `doctrine_chunks` and `kg_facts` (`valid_until` in the past or `valid_from` in the future) are automatically excluded before ranking. Users can prune memories with `!forget <id|query|all>` (and analysts can prune KG entries with `!forget kg <id|query>`).
- **Float16 Matrix Cache:** Embeddings are cached in a contiguous normalized `float16` NumPy matrix (`Float16VectorCache`) for sub-millisecond cosine scoring alongside `FTS5` BM25 Reciprocal Rank Fusion.

---

## 2. Live Ops Scribe & Automated PDF AARs (`!op`)

During org operations, Colonel Moneypenny passively taps per-speaker Whisper transcripts (zero extra GPU cost) to compile After-Action Reports:
- `!op start <operation name>` — begin recording speaker-attributed comms and timeline markers.
- `!op note <observation>` — bookmark key kills, losses, or objectives.
- `!op status` — check elapsed time and logged comms count.
- `!op end` — synthesize a structured Markdown AAR via LLM, index it under `doctrine/aars/` (`classification: org`), and render a formatted PDF into `EXPORTS_DIR` via Pandoc + Typst.

---

## 3. Cascaded & Full-Duplex Voice Modes

Configure under **Settings -> Voice Pipeline** or via `!voice <off|cascaded|duplex>`:
- **`cascaded` (Default):** Per-speaker 512-sample rolling buffer -> ONNX Silero VAD -> resident Vulkan `whisper-server` (`max_utterance_sec=45.0`) -> wake-word guard (`moneypenny`, `penny`, `colonel`) -> deterministic transport command OR SSE sentence-streamed LLM tokens into resident `PiperVoice` on Mixer Bus B while Bus A music smoothly cosine-ducks.
- **`duplex`:** Connects to a local full-duplex S2S WebSocket endpoint (`voice.duplex_ws_url`), streaming 16 kHz RX PCM frames, playing TX PCM on Bus B with `<200 ms` barge-in (`flush_voice`), and routing model tool calls through `BrainDisposer`.
- **Operator Voice Macros (`voice.user_aliases`):** Optional `phrase = !command` mappings editable in Settings (never hardcoded in source).
