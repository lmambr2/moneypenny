"""The two duplex servers share one loopback port and the GPU server needs a high FD limit."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _unit(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_personaplex_quadlet_raises_the_file_descriptor_limit() -> None:
    text = _unit("deploy/quadlets/personaplex-s2s.container")
    assert "PodmanArgs=--ulimit nofile=65536:65536" in text
    assert "LimitNOFILE=65536" in text


def test_duplex_units_cannot_bind_port_8999_together() -> None:
    personaplex = _unit("deploy/quadlets/personaplex-s2s.container")
    cascaded_container = _unit("deploy/quadlets/duplex-s2s.container")
    cascaded_native = _unit("deploy/systemd/moneypenny-duplex.service")
    assert "Conflicts=duplex-s2s.service" in personaplex
    assert "Conflicts=moneypenny-duplex.service" in personaplex
    assert "Conflicts=personaplex-s2s.service" in cascaded_container
    assert "Conflicts=personaplex-s2s.service" in cascaded_native
