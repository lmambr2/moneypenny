"""Torch-free duplex TX gate and teacher-force queue.

Silent PersonaPlex frames must not reach Bus B. A speaking run keeps a few
silent frames so a trailing consonant is not cut off, then emits response.done.
"""

from __future__ import annotations

from collections import deque


class TxGate:
    """Emit PCM while speaking, then response.done after the hangover."""

    def __init__(self, onset_rms: float = 0.008, hangover_frames: int = 3) -> None:
        self.onset_rms = onset_rms
        self.hangover_frames = hangover_frames
        self.speaking = False
        self.silent_streak = 0

    def feed(self, text_token: int, pcm_f32, *, forced: bool = False) -> list[dict]:
        energy = 0.0 if not pcm_f32 else (sum(x * x for x in pcm_f32) / len(pcm_f32)) ** 0.5
        token_active = forced or text_token not in (0, 3)
        energy_active = energy >= self.onset_rms
        if token_active or energy_active:
            self.speaking = True
            self.silent_streak = 0
            return [{"kind": "pcm", "pcm": pcm_f32}]
        if self.speaking:
            self.silent_streak += 1
            events: list[dict] = [{"kind": "pcm", "pcm": pcm_f32}]
            if self.silent_streak >= self.hangover_frames:
                events.append({"kind": "response.done"})
                self.speaking = False
                self.silent_streak = 0
            return events
        return []


class PendingText:
    """Inner-monologue tokens. Each phrase ends with EPAD (0) so the model releases."""

    def __init__(self) -> None:
        self._queue: deque[int] = deque()

    def push_phrase(self, token_ids: list[int]) -> None:
        for tid in token_ids:
            self._queue.append(int(tid))
        self._queue.append(0)

    def pop_forced(self) -> int | None:
        if not self._queue:
            return None
        return self._queue.popleft()

    def clear(self) -> None:
        self._queue.clear()
