# PersonaPlex-7B Full-Duplex Voice Integration Plan (Moneypenny v2 + AMD R9700)

This document is the engineering handoff plan for replacing Moneypenny v2's current VAD-segmented `serve-duplex` shim (`Silero VAD -> Whisper -> /v1/chat/completions -> Piper`) with native **NVIDIA PersonaPlex-7B (`nvidia/personaplex-7b-v1`)** full-duplex speech-to-speech on **AMD Radeon AI PRO R9700 (`gfx1201` / RDNA 4, Linux ROCm 7.2)**.

All changes target branch `dev/personaplex-r9700`. The companion Linux/R9700 HIP kernel patch and benchmark suite live under [`bench/personaplex_r9700/`](../bench/personaplex_r9700/README.md).

---

## 0. System Topology & `AGENTS.md` Invariants (`bigboi` Dual-R9700)

```mermaid
flowchart LR
    TS["TeamSpeak 6 UDP (48 kHz Opus)"] <--> MEDIA["moneypenny-media (Rust)<br/>media/src/audio/pcm.rs + mixer.rs"]
    MEDIA -- "UDS 0x02 RX PCM<br/>(24 kHz mono s16le + flags)" --> APP["moneypenny-app (Python)<br/>DuplexVoiceEngine + Lease Manager"]
    APP -- "UDS 0x03/0x04 TX PCM<br/>(24 kHz mono s16le, gated)" --> MEDIA

    APP <-->|"ws://127.0.0.1:8999/v1/duplex<br/>(raw 24 kHz PCM + JSON control)"| PP["personaplex-s2s (GPU 1 / renderD129)<br/>PersonaPlex-7B dep_q=8 (BF16 or FP8)"]
    APP -.->|"Async parallel VAD segments<br/>(24k -> 16k)"| WHISPER["whisper-server (GPU 0)<br/>large-v3-turbo"]
    WHISPER -.->|"Transcript tap"| OPS["OpsScribe AARs & RoastService"]
    WHISPER -.->|"Deterministic fast-path"| ROUTER["CommandRouter (!skip, !stop, !vol)"]
    WHISPER -.->|"RAG / tool queries"| BRAIN["BrainDisposer + DoctrineStore<br/>Gemma-4-12B / 31B (GPU 0)"]
    BRAIN -.->|"inject_tool_answer<br/>(teacher-forced text_token)"| PP
    APP -.->|"Fallback only (offline S2S)"| PIPER["ResidentPiperTts (CPU)"]
```

### GPU Allocation (`bigboi`)
- **GPU 1 (`HIP_VISIBLE_DEVICES=1` / `/dev/dri/renderD129`):** Dedicated exclusively to **PersonaPlex-7B** (`PERSONAPLEX_DEP_Q=8`, BF16 ~16.4 GiB or RDNA 4 `W8A16` FP8 E4M3 ~11.0 GiB). Uncontended `640 GB/s` GDDR6 bandwidth ensures 64k-context LLM prefills or Vision OCR jobs never cause 80 ms audio frame misses.
- **GPU 0 (`renderD128` or compute primary):** Hosts `Ollama` / `vLLM` (`Gemma-4-12B` / `31B`), `BAAI/bge-large-en-v1.5`, Vision OCR, and resident `whisper-server` (`large-v3-turbo`).
- **CPU:** `moneypenny-media`, `moneypenny-app`, `SpeechDetector` (ONNX Silero VAD v5), and `ResidentPiperTts` (offline fail-safe only).

### Preserved `AGENTS.md` Invariants
1. **"Never put the model between a user and skip."** Deterministic commands (`!skip`, `!stop`, `!pause`, `!resume`, `!vol`, `user_aliases`, bare-`play` rejection) execute via `CommandRouter` directly from the parallel STT transcript tap without passing through PersonaPlex or the LLM.
2. **Smooth cosine Bus A ducking.** Never hard-pause music on voice wake; only emit TX audio frames onto Bus B while PersonaPlex is actively speaking (with hysteresis tail), so Bus A smoothly ducks and unducks.
3. **Default-deny RBAC (`RightsEvaluator`).** Every command or tool call carries the exact `Identity` (`guest < member < dj < analyst < admin`) resolved from the active TeamSpeak `speaker_id`.
4. **Zero cold-spawn subprocesses.** PersonaPlex stays resident over loopback WebSocket; `whisper-server` stays resident; `PiperVoice` stays resident in-process for offline fallback.
5. **Secrets split & English-only source.** `HF_TOKEN` and `STT_API_KEY` are loaded solely from `EnvironmentFile` / `LoadCredential`, never stored in SQLite or returned over HTTP. All source under `media/src/` and `app/src/` remains strictly English-only.

---

## 1. Phase 1 - Rust Media Appliance (`media/`)

PersonaPlex's Mimi codec runs natively at **24 kHz mono** (`1920` samples per `80 ms` frame). Currently `media/src/audio/pcm.rs` downsamples `48 kHz -> 16 kHz`, stripping `8-12 kHz` sibilants and consonant cues before feeding voice upstream.

### `media/src/audio/pcm.rs`
- Add a native `2x` decimation helper preserving `0-12 kHz` speech bandwidth:
  ```rust
  /// Downsample 48 kHz mono or stereo s16le PCM by 2x to 24 kHz mono s16le PCM
  /// using a symmetric 4-tap anti-aliasing FIR ([-1, 9, 9, -1] / 16 half-band kernel)
  /// so Mimi receives full 0-12 kHz speech bandwidth without 48k -> 16k -> 24k loss.
  pub fn downsample_48k_to_24k_mono(pcm: &[u8], channels: u32) -> Result<Vec<i16>>
  ```
  Wait: return `Result<Vec<u8>>` to match `downsample_48k_to_16k_mono`:
  ```rust
  pub fn downsample_48k_to_24k_mono(pcm: &[u8], channels: u32) -> Result<Vec<u8>>;
  ```
  - Handle `channels == 1` and `channels == 2` (downmix `(l + r) / 2` before filtering).
  - Verify DC gain = 1.0 (`(-1 + 9 + 9 - 1) / 16 = 16 / 16`) and clamp output to `[i16::MIN, i16::MAX]`.
  - Input length: 20 ms @ 48 kHz stereo (`960` stereo frames = `3840` bytes) -> 20 ms @ 24 kHz mono (`480` samples = `960` bytes).
  - Handle boundary taps cleanly by clamping sample indices to `[0, total_frames - 1]` (or maintaining a 3-sample per-speaker filter history inside `SpeakerState` to avoid 20 ms boundary clicks).
- Add an exact `2x` integer upsampler fast-path inside `resample_to_48k_stereo`:
  - When `src_rate == 24_000 && src_channels == 1`, skip generic floating-point ratio indexing and emit exact half-band interpolation (even sample verbatim, odd sample linearly/4-tap interpolated between neighbors, duplicated to L/R).
  - Unit tests: verify `downsample_48k_to_24k_mono` preserves length, DC level, and passes a 10 kHz tone cleanly (attenuating >14 kHz aliases); verify `resample_to_48k_stereo` exact `2x` output length (`1920` mono -> `3840 * 2` stereo `i16`).

### `media/src/ipc.rs` & `media/src/main.rs`
- Extend `IpcCommand` (control frame `0x01` JSON):
  ```rust
  SetRxVoiceConfig {
      sample_rate: u32, // 16_000 (default, cascaded) or 24_000 (duplex)
  }
  ```
  - Validate `sample_rate == 16_000 || sample_rate == 24_000`; return an IPC error JSON for unsupported rates.
  - Store in an `AtomicU32` (`rx_voice_rate`, initialized to `16_000`) shared with the TS6 RX voice callback.
- Extend `0x02` `RxVoicePcm` `flags: u8` bitmask backward-compatibly:
  - `0x01` (`RX_FLAG_DTX`): existing DTX silence marker (`1` = DTX).
  - `0x02` (`RX_FLAG_RATE_24K`): `0` = `16 kHz` mono s16le (default), `1` = `24 kHz` mono s16le.
  - `0x04` (`RX_FLAG_IS_WHISPER`): `1` = TeamSpeak client whispered directly to Moneypenny (used by Phase 3 to open a conversational lease immediately without requiring a wake word).
- Wire `ts/live.rs` voice event metadata to pass `is_whisper: bool` alongside decoded PCM into the `RxVoicePcm` sender (check whether `tsclient-rs` exposes whisper target flag on `on_voice_data`; if not, default `is_whisper = false` until exposed).

---

## 2. Phase 2 - Native PersonaPlex `/v1/duplex` Bridge (`personaplex_duplex_server.py`)

Create a standalone entrypoint (housed either in the patched `personaplex-rocm` runtime or launched via `deploy/quadlets/personaplex-s2s.container`) that wraps `MimiModel` + `LMGen` directly behind Moneypenny's existing `GET /health` + `GET /v1/duplex` RFC 6455 WebSocket contract (`app/src/moneypenny/duplex_server.py`).

### Why Replace `moshi/server.py`
- Upstream `moshi/server.py` encodes/decodes audio via `sphn` Opus and polls with `asyncio.sleep(0.001)`, adding 20-40 ms RTT and triple-transcoding loss (`TS Opus -> PCM -> sphn Opus -> PersonaPlex -> sphn Opus -> PCM -> TS Opus`).
- The new bridge speaks **raw 24 kHz mono `s16le` PCM** (`1920` samples = `3840` bytes = `80 ms`) using event-driven `asyncio.Queue`s with zero Opus dependency inside the GPU process.

### Wire Protocol (`GET /health` + `GET /v1/duplex`)
- **`GET /health`**: returns JSON `{"status": "ok", "protocol": "moneypenny-duplex-v1", "backend": "personaplex-7b", "dep_q": 8, "quant": "fp8", "kv_pin_prefix": 120, "voice_prompt": "NATF2.pt", "ready": true}`.
- **Client -> Server (WebSocket `/v1/duplex`):**
  - Binary (`opcode 0x2`) or JSON `input_audio_buffer.append` (`sample_rate`: `16000` or `24000`, `audio`: base64 `s16le`): buffered into an exact `1920`-sample (`80 ms`) `float32` frame ring. If `sample_rate == 16000`, resample to `24000` cleanly before Mimi encode.
  - `{"type": "session.update", "voice_prompt": "NATF2.pt", "text_prompt": "...", "speaker_id": 12}`: optional prompt update (replays cached voice prompt embeddings + system text prompt under session lock).
  - `{"type": "input_text", "text": "..."}`: out-of-band speech (Radio DJ bumpers, `!test`, system announcements). Tokenized into `pending_text_tokens`.
  - `{"type": "inject_tool_answer", "text": "...", "filler": "Checking now."}`: teacher-forced answer from `BrainDisposer` / `DoctrineStore` / `EconomyService` (optionally clears stale queued filler tokens and appends new response tokens).
  - `{"type": "response.cancel"}`: clears `pending_text_tokens` (used on barge-in) **without** pausing the 80 ms `LMGen.step` clock or resetting the KV cache.
  - `{"type": "idle_silence"}`: notifies bridge no active speaker lease is held; bridge feeds `SILENCE_TOKENS` directly into `LMGen.step` (skipping unnecessary Mimi encode if desired, or encoding zero waveform).
- **Server -> Client (WebSocket `/v1/duplex`):**
  - Binary (`opcode 0x2`): raw `24 kHz` mono `s16le` PCM (`3840` bytes per `80 ms` frame) — **only sent while TX gate is `SPEAKING`**. (`DuplexVoiceEngine._ws_rx_pump` in `app/src/moneypenny/voice.py:767-769` already handles `opcode == 0x2` at `24000 Hz` mono!)
  - `{"type": "response.done"}`: emitted once when TX gate transitions from `SPEAKING -> SILENT`, signaling `DuplexVoiceEngine` to call `end_voice_utterance()` and smoothly unduck Bus A.
  - `{"type": "transcript", "speaker_id": 0, "role": "assistant", "text": "..."}`: PersonaPlex's own inner-monologue text token (`tokens[0, 0, 0]`) decoded to UTF-8 text (optional, for Operator Console activity log).

### Critical Fix 1: Bus B Silence & Hysteresis Gate (`media/src/audio/mixer.rs:264`)
In `media/src/audio/mixer.rs`, line 264 computes:
```rust
let voice_active = b.is_some();
let should_duck = self.explicit_duck || voice_active;
```
PersonaPlex outputs a decoded 24 kHz frame **every 80 ms forever**, even while silently listening. Streaming silent frames straight to Bus B **permanently ducks Bus A music to 15%** and leaks Mimi's quiet codec noise floor over music.

**TX Gate State Machine (in `personaplex_duplex_server.py`):**
- Track `speaking: bool = False`, `silent_streak: int = 0`, `onset_rms: float = 0.008` (tunable via `PERSONAPLEX_TX_ONSET_RMS`, ~`-42 dBFS`), `hangover_frames: int = 3` (`240 ms`).
- On each generated 80 ms frame `(text_token, pcm_f32)`:
  - `token_active = text_token not in (0, 3)` (neither `EPAD` nor `PAD`) or `bool(was_forced_token)`.
  - `energy_active = sqrt(mean(pcm_f32**2)) >= onset_rms`.
  - If `token_active or energy_active`:
    - `speaking = True`, `silent_streak = 0`.
    - Emit binary `0x2` `s16le` frame (`np.clip(pcm_f32 * 32767.0, -32768, 32767).astype("<i2").tobytes()`).
  - Else if `speaking`:
    - `silent_streak += 1`.
    - Emit binary `0x2` frame during hangover to avoid clipping trailing consonants.
    - If `silent_streak >= hangover_frames`:
      - `speaking = False`, `silent_streak = 0`.
      - Emit `{"type": "response.done"}`.
- Optional pre-roll ring (`1` frame / `80 ms`): keep the previous silent frame and emit it immediately before the first active frame on `SILENT -> SPEAKING` transition to preserve sharp plosive onsets (`p`, `t`, `k`).

### Critical Fix 2: Inner-Monologue Teacher-Forcing Queue (`pending_text_tokens`)
```python
pending_text_tokens: deque[int] = deque()

# Inside the 80 ms step loop (never blocks waiting for LLM/HTTP):
forced_tok: int | None = None
if pending_text_tokens:
    forced_tok = pending_text_tokens.popleft()
text_tensor = (
    torch.tensor([forced_tok], device=device, dtype=torch.long)
    if forced_tok is not None
    else None
)
tokens = lm_gen.step(codes[:, :, c : c + 1], text_token=text_tensor)
```
- **Word spacing:** Prepend a space token or SentencePiece leading marker (`"\\u2581"` decoded safely via `text_tokenizer.encode(" " + text.strip())`) and append a trailing `EPAD` (`0`) or `PAD` (`3`) frame so the model cleanly releases the floor back to free generation.
- **No pauses, no voice splicing:** Generation never stops; PersonaPlex speaks Doctrine RAG facts, economy quotes, or Radio DJ bumpers in her exact voice and prosody.

### Critical Fix 3: System-Prompt & Voice-Prompt KV Pinning (`K_pin`)
PersonaPlex's ring KV cache holds `C = 3000` frames (`4 minutes` at `12.5 Hz`). After 4 minutes, stock `rope_kv_write` in `fused.hip` wraps `slot = end_old % C` back to slot `0`, evicting Colonel Moneypenny's voice prompt (`NATF2.pt` or custom British `.pt`) and system `persona_prompt`!

Patch `rope_kv_write` in `moshi/moshi/kernels/fused.hip`:
```cpp
// Added argument: int pin_prefix (0 = stock ring buffer behavior)
const int slot = (end_old < (i64)C || pin_prefix <= 0 || pin_prefix >= C)
    ? (int)(end_old % (i64)C)
    : pin_prefix + (int)((end_old - (i64)pin_prefix) % (i64)(C - pin_prefix));
```
- Record `pin_prefix = int(lm_gen._streaming_state.offset)` immediately after `await lm_gen.step_system_prompts_async(mimi)` completes (typically `~120-250` frames depending on prompt length).
- Note on RoPE relative distance: positions stored in the ring cache remain valid because `attn_decode_d128` masks strictly on position / causal `context` (`C`). Ensure the pinned prefix slots are excluded from the sliding-window age eviction mask (`pos - kv_pos < context` OR `slot < pin_prefix`) so attention always attends to the pinned persona & voice prefix.
- Reset `pin_prefix = 0` during `warmup()` and prompt reloads.

---

## 3. Phase 3 - Python Multi-Speaker Lease, Barge-In & Sidecar Brain (`app/src/moneypenny/`)

### `app/src/moneypenny/config.py`
Add to `VoiceSettings`:
```python
class VoiceSettings(BaseModel):
    # ... existing fields ...
    duplex_rx_rate: Literal[16000, 24000] = 24000
    duplex_lease_sec: float = Field(default=25.0, ge=5.0, le=120.0)
    duplex_voice_prompt: str = "NATF2.pt"
    duplex_parallel_stt: bool = True
```
Ensure `voice_rebuild_keys` in `app/src/moneypenny/runtime.py` includes `duplex_rx_rate` and `duplex_voice_prompt`, and `reload_settings()` sends `SetRxVoiceConfig` (`24000` for `duplex`, `16000` for `cascaded`) whenever the IPC socket connects or voice mode changes.

### `app/src/moneypenny/ipc_client.py`
- Update `0x02` `RxVoicePcm` parser to decode `dtx = bool(flags & 0x01)`, `sample_rate = 24000 if (flags & 0x02) else 16000`, `is_whisper = bool(flags & 0x04)`.
- Add `async def set_rx_voice_config(self, sample_rate: int) -> bool`.
- Update `VoiceEngine.push_rx_pcm` protocol (with default `sample_rate: int = 16000, is_whisper: bool = False` keyword defaults to avoid breaking existing callers/tests).

### `app/src/moneypenny/voice.py` - `DuplexVoiceEngine`
1. **Multi-Speaker Conversational Lease State Machine:**
   - State: `_lease_speaker_id: int | None`, `_lease_expires_at: float`, `_channel_human_count: int`.
   - Lease opens (or refreshes TTL to `now + settings.duplex_lease_sec`) when:
     - `is_whisper` is `True` (direct TS6 whisper to Moneypenny), OR
     - `_channel_human_count == 1` (1-on-1 conversation in channel; no cross-talk risk), OR
     - Parallel `WhisperServerClient` transcript matches `extract_wake_payload(transcript, wake_words)`.
   - While `now < _lease_expires_at`:
     - Stream PCM from `_lease_speaker_id` directly to PersonaPlex (`opcode 0x2` raw PCM or `input_audio_buffer.append` with `sample_rate=sample_rate`) for `<200 ms` turn-taking, backchannels, and barge-in.
     - Audio from *other* speakers still feeds the parallel VAD/STT buffer (so OpsScribe logs everyone and another user can steal focus with a wake word), **never** into PersonaPlex's single audio channel.
   - When lease expires: send `{"type": "idle_silence"}` so PersonaPlex rests quietly until the next trigger.
2. **Non-Destructive Barge-In:**
   - In `DuplexVoiceEngine.push_rx_pcm`:
     ```python
     if self._bot_speaking and speaker_id == self._lease_speaker_id and self.vad.is_speech(speaker_id, pcm_16k):
         await self.ipc.flush_voice()        # Instant <50 ms Bus B flush (no permanent duck glitch)
         self._active_utterance = 0
         self._bot_speaking = False
         await self.ipc.set_duck(False)
         if self._ws is not None and self._ws_connected:
             await self._ws.send_json({"type": "response.cancel"})  # Clears pending_text_tokens only
         # DO NOT drop user PCM: continue streaming to PersonaPlex so LMGen hears the interruption.
     ```
   - Note: `SpeechDetector` (Silero VAD v5) requires `16 kHz` `512`-sample frames. When RX arrives at `24 kHz`, maintain a fast `3 -> 2` linear/polyphase downsampler helper `downsample_24k_to_16k_mono(pcm: bytes) -> bytes` in `voice.py` feeding **only** Silero VAD + `WhisperServerClient`, keeping the untouched `24 kHz` stream going to PersonaPlex.
3. **Parallel `WhisperServerClient` Tap + Deterministic Fast-Path + `BrainDisposer` Sidecar:**
   - When `duplex_parallel_stt` is enabled, reuse `CascadedVoiceEngine`'s per-speaker VAD utterance accumulation (`_SpeakerBuffer`) inside `DuplexVoiceEngine`.
   - On utterance flush:
     - Call `WhisperServerClient.transcribe(audio_16k)` asynchronously (never blocking audio pump).
     - Fire `on_transcript(speaker_id, transcript)` -> feeds `OpsScribe` PDF AARs & `RoastService`.
     - Run `extract_wake_payload` -> `voice_command_shape_ok` -> `skills.match_voice_utterance`.
       - If deterministic command (`!skip`, `!stop`, `!vol`, `user_aliases`, skill): execute immediately via `CommandRouter` using `Identity(speaker_id)` and send a short confirmation via `inject_tool_answer` (or `input_text`).
       - If conversational query needing RAG/tools (either while lease is active or on wake word): route through `runtime._stream_ai_turn` / `BrainDisposer` (rank-gated `DoctrineStore`, `EconomyService`, `ValheimModService`) and push the concise spoken answer into PersonaPlex via `inject_tool_answer`.
   - Keep `DuplexVoiceEngine.speak(text)` wired to `input_text` when `_ws_connected` is `True` (so Radio DJ bumpers use PersonaPlex's voice), falling back to `self.fallback_tts` (`ResidentPiperTts`) when offline.
   - Note on `echo` guard: ignore `transcript` updates while `self._bot_speaking` is `True` only if needed for TeamSpeak loopback echo; TS6 clients already apply acoustic echo cancellation, and per-speaker RX streams only contain remote user microphones.

### `app/src/moneypenny/runtime.py`
- Pass `on_utterance=self._on_voice_utterance` (or a dedicated `on_sidecar_utterance` callback returning text to inject rather than calling `speak_stream`) and `get_channel_human_count=...` into `DuplexVoiceEngine`.
- On `ipc_connected` and `reload_settings`, send `await self.ipc.set_rx_voice_config(self.settings.voice.duplex_rx_rate if self.settings.voice.mode == "duplex" else 16000)`.
- Update `test_voice_echo_and_duplex` coverage for `24 kHz` frames, lease transitions, and sidecar injection.

---

## 4. Phase 4 - Deployment Units & Acceptance Test Matrix

### `deploy/quadlets/personaplex-s2s.container` (New)
- Rootless Podman Quadlet (mirrors `whisper-server.container` rules from `AGENTS.md`):
  - `GroupAdd=keep-groups`
  - **No `:Z`** SELinux relabeling
  - Pass compute card **only**: `AddDevice=/dev/dri/renderD129:/dev/dri/renderD129` and `AddDevice=/dev/kfd:/dev/kfd`
  - `PublishPort=127.0.0.1:8999:8999`
  - `Environment=PERSONAPLEX_DEP_Q=8`
  - `Environment=PERSONAPLEX_FP8=1` (switch to `0` after listening A/B if BF16 preferred)
  - `EnvironmentFile=%h/.config/moneypenny/secrets.env` (for `HF_TOKEN`)
  - Mount cached Hugging Face weights & tune cache read-write at `~/.cache/huggingface` and `~/.cache/personaplex-rocm`
  - `HealthCmd=curl -fsS http://127.0.0.1:8999/health`
- Retain `deploy/systemd/moneypenny-duplex.service` as the native non-container fallback unit.

### Required Verification & Test Matrix
| Layer | Test | Pass Criteria |
|---|---|---|
| Rust (`media/`) | `pcm::tests::downsample_48k_to_24k_mono_*` | Exact 2x frame reduction, DC gain 1.0, 10 kHz tone preserved |
| Rust (`media/`) | `ipc::tests::rx_voice_flags_roundtrip` | `dtx`, `rate_24k`, `is_whisper` decode cleanly; `0x00`/`0x01` legacy compatible |
| Python (`app/tests/`) | `test_duplex_lease.py` | Multi-speaker chatter ignored without lease; whisper/1-on-1/wake opens lease; TTL expiry emits `idle_silence` |
| Python (`app/tests/`) | `test_duplex_barge_in.py` | Speech during `_bot_speaking` calls `flush_voice()` + `response.cancel` while keeping RX PCM flowing |
| Python (`app/tests/`) | `test_duplex_silence_gate.py` | Silent PersonaPlex frames do not stream to Bus B; `response.done` unducks Bus A after 3 hangover frames |
| Python (`app/tests/`) | `test_duplex_sidecar_rag.py` | `!skip` executes deterministically without model wait; RAG answer injects via `inject_tool_answer` under speaker's `RightsEvaluator` rank |
| Live (`bigboi`) | `bench/personaplex_r9700/run_r9700_suite.sh` | `bf16_dep16` == `bf16_dep8` token/PCM exact match; 3000-ctx paced p99 < 80 ms, 0 misses; 10-min listening A/B BF16 vs INT8 vs FP8 |
| Live (`bigboi`) | 10-minute TS6 soak w/ music + voice | Bus A music plays at 100% while idle, smoothly ducks during speech, unducks on turn end; >4 min session preserves British persona |
