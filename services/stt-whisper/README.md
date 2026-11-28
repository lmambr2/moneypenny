# stt-whisper — faster-whisper fallback image

HTTP contract compatible with `crates/mp-voice/src/stt.rs`.

The primary server image is [`../stt-whisper-cpp`](../stt-whisper-cpp/) (`whisper.cpp` + Vulkan).
This directory remains the CPU/CUDA `faster-whisper` fallback image.
See [docs/voice-backends.md](../../docs/voice-backends.md).

## No KWS

Enable bot `voice.textWakeFallback`.
