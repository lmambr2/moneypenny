import sys
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from bench.personaplex_r9700.duplex_gate import PendingText, TxGate


class TestTxGate(unittest.TestCase):
    def test_silence_emits_nothing(self):
        """Silence (token 3, rms 0) emits nothing and speaking stays False."""
        gate = TxGate()
        events = gate.feed(3, [0.0] * 16)
        self.assertEqual(events, [])
        self.assertFalse(gate.speaking)

    def test_active_token_then_hangover(self):
        """Active token emits pcm; next 2 silent frames still emit pcm;
        3rd silent frame emits pcm and response.done; following silent frame emits nothing."""
        gate = TxGate(hangover_frames=3)

        # Active token (not 0 or 3)
        events = gate.feed(1, [0.01] * 16)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "pcm")
        self.assertTrue(gate.speaking)

        # Silent frame 1 - still emits pcm (hangover not reached)
        events = gate.feed(3, [0.0] * 16)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "pcm")
        self.assertTrue(gate.speaking)

        # Silent frame 2 - still emits pcm
        events = gate.feed(3, [0.0] * 16)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "pcm")
        self.assertTrue(gate.speaking)

        # Silent frame 3 - emits pcm AND response.done (hangover reached)
        events = gate.feed(3, [0.0] * 16)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["kind"], "pcm")
        self.assertEqual(events[1]["kind"], "response.done")
        self.assertFalse(gate.speaking)

        # Silent frame 4 - emits nothing (not speaking anymore)
        events = gate.feed(3, [0.0] * 16)
        self.assertEqual(events, [])

    def test_energy_above_onset_counts_as_active(self):
        """Energy above 0.008 with token 3 counts as active."""
        gate = TxGate(onset_rms=0.008)
        # Token 3 (PAD) but energy >= 0.008 should be active
        events = gate.feed(3, [0.01] * 16)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "pcm")
        self.assertTrue(gate.speaking)


class TestPendingText(unittest.TestCase):
    def test_push_and_pop(self):
        """push_phrase([4, 5]) then two pop_forced calls return 4 then 5 then 0 then None."""
        queue = PendingText()
        queue.push_phrase([4, 5])

        self.assertEqual(queue.pop_forced(), 4)
        self.assertEqual(queue.pop_forced(), 5)
        self.assertEqual(queue.pop_forced(), 0)  # EPAD
        self.assertIsNone(queue.pop_forced())

    def test_clear_drops_queued(self):
        """clear() drops queued ids."""
        queue = PendingText()
        queue.push_phrase([1, 2, 3])
        queue.clear()
        self.assertIsNone(queue.pop_forced())


if __name__ == "__main__":
    unittest.main()