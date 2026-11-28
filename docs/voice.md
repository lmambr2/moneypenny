# Voice Loop

**Goal (DESIGN §10):** Inbound TeamSpeak audio → STT sidecar → the same control router as chat → optional Piper TTS reply.

Implemented in [`crates/mp-voice/`](../crates/mp-voice/) (`VoicePipeline`, per-speaker Opus decoding, energy VAD, watchword/KWS gate, HTTP STT/TTS clients) and wired in [`crates/moneypenny/src/bot.rs`](../crates/moneypenny/src/bot.rs). Whisper stays out of process.

## Sidecars

See **[voice-backends.md](./voice-backends.md)**.

| Service | Profile | URL (Docker) | Purpose |
|---------|---------|--------------|---------|
| **`stt-whisper`** | **`voice-server`** | `http://stt-whisper:9000` | `whisper.cpp` (Vulkan / CPU) |
| **`piper-tts`** | **`voice-server`** | `http://piper-tts:8880` | British female Piper (`en_GB-cori-medium`) |
| `stt-mock` | `voice-dev` | host `:9001` | CI stub |

```bash
./scripts/voice-profile.sh
# x86 AMD: whisper.cpp Vulkan (medium default)
export STT_MODEL=medium STT_DEVICE=vulkan WHISPER_VULKAN=1
docker compose -f docker-compose.yml -f docker-compose.server.yml --profile voice-server up -d --build
```

## Smoke tests

```bash
./scripts/voice-smoke.sh --up-mock --no-tts   # CI-fast STT only
./scripts/voice-smoke.sh --up server          # server voice stack
./scripts/ci-validate.sh
```

## Enable in Settings

1. Settings → AI & Permissions → **Voice loop** → enable.
2. STT `http://stt-whisper:9000`, TTS `http://piper-tts:8880`, voice **`en_GB-cori-medium`** (British medium; samples at [piper-samples](https://rhasspy.github.io/piper-samples/)).
3. Turn on **text wake fallback** (`textWakeFallback: true`) — Whisper has no separate KWS.
4. **Watchword** defaults to `moneypenny` — say **"Moneypenny, pause"**.
5. **Check** + synthetic **Test** (transcript `Moneypenny pause`).

## HTTP contract

`stt-whisper` and `stt-mock` implement the contract used by `crates/mp-voice/src/stt.rs`:

- `GET /health` → `{ "ok": true, "streaming": true, … }`
- `POST /asr` — batch offline decode
- `POST /asr/stream` — streaming chunks; headers `X-Client-Id`, `X-Sample-Rate`, `X-Channels` → `{ "partial", "final", "speaking" }`
- `DELETE /asr/stream` — reset per-speaker session (`X-Client-Id`)

## API (admin)

| Endpoint | Purpose |
|----------|---------|
| `GET /api/bot/voice/status` | Sidecar probes + pipeline active flag |
| `POST /api/bot/voice/test` | `{ "transcript": "Moneypenny pause", "speak": false }` |
| `GET /api/bot/voice/under-music-check` | Synthetic under-music command routing suite |

## Watchword & ducking

Voice commands require the configured **watchword** (default `moneypenny`) before the command:

- **"Moneypenny, pause"** — watchword + command in one breath
- **"Moneypenny"** … then **"pause"** within 15 seconds — two-step wake (music stays ducked while listening)
- **"Hey Moneypenny, play jazz"**

Music ducks briefly via volume attenuation (`AudioPlayer::duck_for_stt()` / `restore_from_stt_duck()`, default `duckMusicVolume: 15`) rather than hard-pausing playback, avoiding pause/resume entanglement. After a watchword-only utterance, playback stays ducked for up to `listenWindowMs` (≥ 15 s) and restores immediately when ducking ends. TTS replies park the current track and resume on `TrackEnd` unless the command itself paused or stopped playback.

For multi-person ops discipline, see **[voice-priority-session-discipline.md](./voice-priority-session-discipline.md)**.

### Under-music reliability

| Path | When | Notes |
|------|------|-------|
| **Text wake** | `textWakeFallback: true` (default for Whisper) | "Moneypenny pause" in one utterance — no KWS required |
| **Armed follow-up** | After wake, within `listenWindowMs` | Bare "pause" / "skip" while music stays ducked |
| **Chat/text** | Always | `!pause` / dashboard still work if voice fails |

```bash
./scripts/voice-under-music-check.sh
```

Unit source: `crates/mp-voice/src/under_music.rs`.

## Under-music tips

- Keep **Duck music while listening** on; default duck volume **15** (raise toward 25–40 if music is too quiet; lower toward 10 if STT struggles).
- Keep **Listen window** ≥ 15 s so "Moneypenny" … "pause" works without re-saying the watchword.
- Prefer short transport verbs (`pause`, `skip`, `clear`, `next`); never add English-word alias maps.