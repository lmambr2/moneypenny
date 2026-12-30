"""Re-export the app TX gate so bench tests and the duplex server share one implementation."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "app" / "src" / "moneypenny" / "duplex_gate.py"
_spec = importlib.util.spec_from_file_location("_mp_duplex_gate", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError(f"duplex gate source missing: {_PATH}")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

TxGate = _mod.TxGate
PendingText = _mod.PendingText
