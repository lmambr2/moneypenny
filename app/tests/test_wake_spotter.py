"""CPU keyword spotter: full name opens the floor, flush drains Zipformer tail, streams stay bounded."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

MODEL = Path(os.environ.get("MONEYPENNY_KWS_MODEL", ""))
PIPER = Path(os.environ.get("MONEYPENNY_PIPER_MODEL", ""))


def test_short_aliases_stay_off_the_fast_path() -> None:
    from moneypenny.kws import fast_wake_words

    assert fast_wake_words(["moneypenny", "penny", "colonel"]) == ["moneypenny"]


def test_spotter_flush_bounded_streams_and_remove_speaker() -> None:
    from moneypenny.kws import SherpaWakeSpotter

    class _FakeStream:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.frames = 0

        def accept_waveform(self, sample_rate: int, samples: np.ndarray) -> None:
            assert sample_rate == 16000
            self.frames += len(samples)

    class _FakeBackend:
        def __init__(self) -> None:
            self.created = 0
            self.resets = 0
            self.last_stream: _FakeStream | None = None

        def create_stream(self) -> _FakeStream:
            self.created += 1
            return _FakeStream(self.created)

        def is_ready(self, stream: _FakeStream) -> bool:
            return stream.frames >= 320 * 5

        def decode_stream(self, stream: _FakeStream) -> None:
            self.last_stream = stream

        def get_result(self, stream: _FakeStream) -> str:
            return "MONEYPENNY" if stream.frames >= 320 * 5 else ""

        def reset_stream(self, stream: _FakeStream) -> None:
            self.resets += 1
            stream.frames = 0

    spotter = object.__new__(SherpaWakeSpotter)
    spotter._words = ["moneypenny"]
    spotter._max_speakers = 2
    spotter._spotter = _FakeBackend()
    spotter._streams = {}

    # Calling flush on an unseen speaker does nothing.
    assert spotter.flush(99) is None

    # First speech frame creates stream, not ready yet.
    assert spotter.feed(1, b"\x01\x00" * 320) is None
    # Flushing trailing silence advances the tail and fires the wake word.
    assert spotter.flush(1, frames=24) == "moneypenny"
    assert spotter._spotter.resets == 1

    # Bounded stream cache evicts oldest speaker past max_speakers=2.
    spotter.feed(2, b"\x00\x00" * 320)
    spotter.feed(3, b"\x00\x00" * 320)
    assert list(spotter._streams.keys()) == [2, 3]

    # remove_speaker drops speaker state cleanly.
    spotter.remove_speaker(2)
    assert list(spotter._streams.keys()) == [3]


def _say(text: str) -> np.ndarray:
    import io
    import wave

    from piper_tts import PiperVoice
    from piper_tts.config import SynthesisConfig

    voice = PiperVoice.load(str(PIPER))
    config = SynthesisConfig(noise_scale=0.0, noise_w_scale=0.0, normalize_audio=False)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        voice.synthesize_wav(text, handle, syn_config=config)
    buf.seek(0)
    with wave.open(buf) as handle:
        pcm = handle.readframes(handle.getnframes())
        rate = handle.getframerate()
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    count = int(len(samples) * 16000 / rate)
    grid = np.linspace(0, max(len(samples) - 1, 1), count)
    return np.interp(grid, np.arange(len(samples)), samples).astype(np.float32)


def _hits(spotter, samples: np.ndarray) -> list[str]:
    pcm = np.clip(samples, -32768, 32767).astype(np.int16).tobytes()
    found: list[str] = []
    for start in range(0, len(pcm), 640):
        hit = spotter.feed(1, pcm[start : start + 640])
        if hit:
            found.append(hit)
    return found


@pytest.mark.skipif(not MODEL.is_dir() or not PIPER.is_file(), reason="local wake model is not installed")
def test_the_name_in_a_sentence_hits_and_a_decoy_does_not() -> None:
    from moneypenny.kws import SherpaWakeSpotter

    spotter = SherpaWakeSpotter(str(MODEL), ["moneypenny", "penny", "colonel"])
    lead = np.zeros(8000, dtype=np.float32)
    phrase = np.concatenate([lead, _say("Moneypenny play some music")])
    decoy = np.concatenate([lead, _say("play some music please")])
    assert _hits(spotter, phrase) == ["moneypenny"]
    assert _hits(spotter, decoy) == []


@pytest.mark.skipif(not MODEL.is_dir() or not PIPER.is_file(), reason="local wake model is not installed")
def test_the_name_alone_hits_once_the_pause_arrives() -> None:
    from moneypenny.kws import SherpaWakeSpotter

    spotter = SherpaWakeSpotter(str(MODEL), ["moneypenny"])
    audio = np.concatenate(
        [np.zeros(8000, dtype=np.float32), _say("Moneypenny"), np.zeros(16000, dtype=np.float32)]
    )
    assert _hits(spotter, audio) == ["moneypenny"]
