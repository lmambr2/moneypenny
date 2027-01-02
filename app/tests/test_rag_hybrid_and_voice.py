"""Tests for rank-isolated SQLite hybrid RAG, path containment, file-drop, and voice guards."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from moneypenny.config import RagSettings, RightsSettings, Secrets
from moneypenny.db.store import Database
from moneypenny.rag import DoctrineStore, FileDropWatcher, parse_frontmatter, safe_doctrine_name
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.voice import WhisperServerClient, extract_wake_payload, voice_command_shape_ok


def test_secret_classification_is_stored_as_classified() -> None:
    parsed = parse_frontmatter("---\nclassification: secret\n---\n# Fleet\n\nBody.\n")
    assert parsed.classification == "classified"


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

    member = Identity(source="ts_chat", uid="u1", name="Member", server_groups=("7",))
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


@pytest.mark.asyncio
async def test_whisper_client_supports_whisper_cpp_and_openai_v1_transcriptions() -> None:
    # Backwards-compatible 10-arg positional construction of Secrets remains intact
    legacy_secrets = Secrets("", "", "", "", "", "", "", "", "", "s")
    assert legacy_secrets.stt_api_key == ""

    sample_pcm = b"\x00\x01" * 1600

    # Case A: whisper.cpp /inference endpoint
    paths_a: list[str] = []

    async def handler_a(request: httpx.Request) -> httpx.Response:
        paths_a.append(request.url.path)
        if request.url.path == "/inference":
            return httpx.Response(200, json={"text": "  Moneypenny skip  "})
        return httpx.Response(404)

    client_a = WhisperServerClient("http://stt.local:9000")
    await client_a._client.aclose()
    client_a._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_a))
    try:
        assert await client_a.transcribe(sample_pcm) == "Moneypenny skip"
        assert client_a._resolved_mode == "whisper_cpp"
        assert paths_a == ["/inference"]
    finally:
        await client_a.close()

    # Case B: explicit OpenAI /v1 URL with model + API key + /health -> /v1/models fallback
    seen_b: list[tuple[str, str, str, str]] = []

    async def handler_b(request: httpx.Request) -> httpx.Response:
        body_text = request.content.decode("utf-8", errors="ignore")
        seen_b.append(
            (
                request.method,
                request.url.path,
                request.headers.get("authorization", ""),
                body_text,
            )
        )
        if request.method == "POST" and request.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "deploy bigboi"})
        if request.method == "GET" and request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "Systran/faster-whisper-large-v3"}]})
        return httpx.Response(404)

    client_b = WhisperServerClient(
        "http://stt.local:8000/v1",
        model="Systran/faster-whisper-large-v3",
        api_key="sk-stt",
    )
    await client_b._client.aclose()
    client_b._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_b))
    try:
        assert await client_b.transcribe(sample_pcm) == "deploy bigboi"
        assert seen_b[0][1] == "/v1/audio/transcriptions"
        assert seen_b[0][2] == "Bearer sk-stt"
        assert "Systran/faster-whisper-large-v3" in seen_b[0][3]
        h = await client_b.health()
        assert h["ok"] is True
        assert [row[1] for row in seen_b[1:]] == ["/health", "/v1/models"]
    finally:
        await client_b.close()

    # Case C: bare host falls back 404 /inference -> 200 /v1/audio/transcriptions and caches mode
    calls_c: list[str] = []

    async def handler_c(request: httpx.Request) -> httpx.Response:
        calls_c.append(request.url.path)
        if request.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "cached openai route"})
        return httpx.Response(404)

    client_c = WhisperServerClient("http://stt.local:9000")
    await client_c._client.aclose()
    client_c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_c))
    try:
        assert await client_c.transcribe(sample_pcm) == "cached openai route"
        assert client_c._resolved_mode == "openai"
        assert calls_c == ["/inference", "/v1/audio/transcriptions"]
        calls_c.clear()
        assert await client_c.transcribe(sample_pcm) == "cached openai route"
        assert calls_c == ["/v1/audio/transcriptions"]
    finally:
        await client_c.close()

    # Case D: local whisper-cli server speaks raw PCM on POST /asr
    seen_d: list[tuple[str, bytes, str]] = []

    async def handler_d(request: httpx.Request) -> httpx.Response:
        seen_d.append((request.url.path, request.content, request.headers.get("x-sample-rate", "")))
        if request.url.path == "/asr" and request.headers.get("x-sample-rate") == "16000":
            return httpx.Response(200, json={"text": " Moneypenny "})
        return httpx.Response(404)

    client_d = WhisperServerClient("http://stt.local:9000")
    await client_d._client.aclose()
    client_d._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_d))
    try:
        assert await client_d.transcribe(sample_pcm) == "Moneypenny"
        assert client_d._resolved_mode == "pcm_asr"
        assert [row[0] for row in seen_d] == ["/inference", "/v1/audio/transcriptions", "/asr"]
        assert seen_d[-1][1] == sample_pcm
        seen_d.clear()
        assert await client_d.transcribe(sample_pcm) == "Moneypenny"
        assert [row[0] for row in seen_d] == ["/asr"]
    finally:
        await client_d.close()
