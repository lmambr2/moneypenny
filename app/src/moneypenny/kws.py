"""CPU keyword spotter. The cascaded path does not call it.

The spotter listens on the live 20 ms frames and opens the floor as the name
is said. Short aliases stay on the transcription path: a common word such as
"penny" or "colonel" would open the floor in ordinary speech.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import numpy as np

_MIN_WAKE_CHARS = 8
_SILENCE = b"\x00\x00" * 320


def fast_wake_words(wake_words: list[str]) -> list[str]:
    """Wake words the spotter may open on. Short aliases are left out."""
    chosen: list[str] = []
    seen: set[str] = set()
    for word in wake_words:
        cleaned = " ".join(word.lower().split())
        key = "".join(ch for ch in cleaned if ch.isalnum())
        if len(key) < _MIN_WAKE_CHARS or key in seen:
            continue
        seen.add(key)
        chosen.append(cleaned)
    return chosen


def _model_file(root: Path, stem: str, *, int8: bool) -> Path:
    matches = [
        path
        for path in sorted(root.glob(f"{stem}*.onnx"))
        if path.is_file() and path.resolve().is_relative_to(root)
    ]
    if not matches:
        raise FileNotFoundError(f"missing {stem} model in {root}")
    # The int8 decoder missed the name. Encoder and joiner stay int8.
    preferred = [path for path in matches if path.name.endswith(".int8.onnx") == int8]
    pool = preferred or matches
    chunked = [path for path in pool if "chunk-16" in path.name]
    return chunked[0] if chunked else pool[0]


class SherpaWakeSpotter:
    """One sherpa-onnx spotter, with a stream per speaker.

    `feed` returns the configured wake word, or None. A hit is only returned
    when the model result is one of the enrolled words.
    """

    def __init__(
        self,
        model_dir: str,
        wake_words: list[str],
        *,
        keywords_score: float = 2.0,
        threshold: float = 0.25,
    ) -> None:
        import sentencepiece as spm
        import sherpa_onnx

        self._words = fast_wake_words(wake_words)
        if not self._words:
            raise ValueError("no wake word long enough for the fast spotter")
        root = Path(model_dir).resolve()
        tokens = root / "tokens.txt"
        bpe = root / "bpe.model"
        if not tokens.is_file() or not bpe.is_file():
            raise FileNotFoundError(f"wake model is incomplete: {root}")
        encoder = _model_file(root, "encoder", int8=True)
        decoder = _model_file(root, "decoder", int8=False)
        joiner = _model_file(root, "joiner", int8=True)
        piece = spm.SentencePieceProcessor()
        piece.load(str(bpe))
        lines = [" ".join(piece.encode(word.upper(), out_type=str)) for word in self._words]
        fd, keywords_path = tempfile.mkstemp(prefix="wake-keywords-", suffix=".txt")
        os.close(fd)
        Path(keywords_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._keywords_path = keywords_path
        self._spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(tokens),
            encoder=str(encoder),
            decoder=str(decoder),
            joiner=str(joiner),
            keywords_file=self._keywords_path,
            num_threads=1,
            provider="cpu",
            keywords_threshold=threshold,
            keywords_score=keywords_score,
        )
        Path(self._keywords_path).unlink(missing_ok=True)
        self._streams: dict[int, object] = {}

    def feed(self, speaker_id: int, pcm: bytes) -> str | None:
        if not pcm:
            pcm = _SILENCE
        stream = self._streams.get(speaker_id)
        if stream is None:
            stream = self._spotter.create_stream()
            self._streams[speaker_id] = stream
        samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        stream.accept_waveform(16000, samples)
        hit: str | None = None
        while self._spotter.is_ready(stream):
            self._spotter.decode_stream(stream)
            found = self._match(str(self._spotter.get_result(stream)))
            if found:
                hit = found
                self._spotter.reset_stream(stream)
        return hit

    def _match(self, result: str) -> str | None:
        folded = "".join(ch for ch in result.lower() if ch.isalnum())
        if not folded:
            return None
        for word in self._words:
            if "".join(ch for ch in word if ch.isalnum()) == folded:
                return word
        return None
