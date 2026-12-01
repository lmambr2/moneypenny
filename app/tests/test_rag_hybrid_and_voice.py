"""Tests for rank-isolated SQLite hybrid RAG, path containment, file-drop, and voice guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from moneypenny.config import RagSettings, RightsSettings
from moneypenny.db.store import Database
from moneypenny.rag import DoctrineStore, FileDropWatcher, safe_doctrine_name
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.voice import extract_wake_payload, voice_command_shape_ok


@pytest.mark.asyncio
async def test_hybrid_rag_enforces_rank_isolation_before_scoring(tmp_path: Path) -> None:
    db = Database(tmp_path / "rag.db")
    rights = RightsEvaluator(RightsSettings())
    store = DoctrineStore(tmp_path / "doctrine", db, rights, RagSettings(), llm=None)

    # Insert an unclassified doc and a classified doc with identical vector & keywords
    db.replace_doctrine_doc(
        source="public/sop.md",
        title="Public SOP",
        classification="unclassified",
        tags="comms",
        valid_until=None,
        content_sha256="aaa",
        total_bytes=60,
        chunks=[
            {
                "heading": "Comms",
                "content": "Standard frequency protocol for escort wing operations.",
                "embedding": [1.0, 0.0, 0.0, 0.0],
            }
        ],
    )
    db.replace_doctrine_doc(
        source="black/op-hydra.md",
        title="Operation Hydra",
        classification="classified",
        tags="hydra",
        valid_until=None,
        content_sha256="bbb",
        total_bytes=80,
        chunks=[
            {
                "heading": "Target",
                "content": "Operation Hydra secret strike frequency and staging vector.",
                "embedding": [1.0, 0.0, 0.0, 0.0],
            }
        ],
    )

    member = Identity(source="ts_chat", uid="u1", name="Member", server_groups=("Member",))
    admin = Identity(source="ts_chat", uid="u2", name="Commander", web_role=Role.ADMIN)

    member_hits = db.search_doctrine_hybrid(
        "Hydra frequency staging",
        allowed_classifications=rights.allowed_classifications(member),
        query_embedding=[1.0, 0.0, 0.0, 0.0],
    )
    assert all(h.payload["classification"] != "classified" for h in member_hits)
    assert all("Hydra" not in h.payload["content"] for h in member_hits)

    admin_hits = db.search_doctrine_hybrid(
        "Hydra frequency staging",
        allowed_classifications=rights.allowed_classifications(admin),
        query_embedding=[1.0, 0.0, 0.0, 0.0],
    )
    assert any(h.payload["source"] == "black/op-hydra.md" for h in admin_hits)
    db.close()
    assert store is not None


def test_doctrine_path_traversal_blocked() -> None:
    assert safe_doctrine_name("ops/comms.md") == "ops/comms.md"
    assert safe_doctrine_name("../etc/passwd") is None
    assert safe_doctrine_name("/etc/passwd") is None
    assert safe_doctrine_name("ops/../../secret.md") is None
    assert safe_doctrine_name("bad\x00name.md") is None


@pytest.mark.asyncio
async def test_file_drop_ingests_markdown_and_skips_symlinks(tmp_path: Path) -> None:
    ts_files = tmp_path / "ts_files"
    chan = ts_files / "virtualserver_1" / "channel_5"
    chan.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret Outside File", encoding="utf-8")
    (chan / "escape.md").symlink_to(outside)
    (chan / "brief.md").write_text("---\ntitle: Brief\nclassification: org\n---\n# Alpha\nReady.", encoding="utf-8")

    db = Database(tmp_path / "drop.db")
    rights = RightsEvaluator(RightsSettings())
    doctrine = DoctrineStore(tmp_path / "doctrine", db, rights, RagSettings())
    watcher = FileDropWatcher(ts_files, db, doctrine, tmp_path / "music")

    items = await watcher.poll_once()
    names = [i["name"] for i in items]
    assert "brief.md" in names
    assert "escape.md" not in names
    # Second poll is a no-op (already ingested)
    assert await watcher.poll_once() == []
    db.close()


def test_voice_wake_and_false_positive_guards() -> None:
    wakes = ["moneypenny", "penny"]
    assert extract_wake_payload("hey everyone let's pause here", wakes) is None
    assert extract_wake_payload("Moneypenny, skip", wakes) == "skip"

    # Bare "play" MUST be rejected (AGENTS.md §4)
    assert voice_command_shape_ok("play") == (False, None)
    assert voice_command_shape_ok("now") == (False, None)
    assert voice_command_shape_ok("skip") == (True, "!skip")
    assert voice_command_shape_ok("play synthwave classics") == (True, "!play synthwave classics")
    assert voice_command_shape_ok("volume 45") == (True, "!vol 45")
    assert voice_command_shape_ok("what is the quantanium yield") == (True, None)
