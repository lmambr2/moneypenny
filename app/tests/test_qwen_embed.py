"""Query prefix, defaults, and stored-vector replacement."""

from __future__ import annotations

import json

import httpx
import pytest

from moneypenny.brain import QUERY_EMBED_PREFIX, LlmClient
from moneypenny.config import LlmSettings, Secrets
from moneypenny.db.store import Database
from moneypenny.reembed import reembed_stored


def _secrets() -> Secrets:
    return Secrets("", "", "", "", "", "", "", "", "", "s")


@pytest.mark.asyncio
async def test_query_prefix_is_not_applied_to_stored_text() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.0, 1.0]}]})

    client = LlmClient(LlmSettings(), _secrets())
    original = client._client
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await client.embed(["Hold the pad."])
        await client.embed(["Hold the pad."], query=True)
    finally:
        await client.close()
        await original.aclose()
    assert seen[0]["input"] == ["Hold the pad."]
    assert seen[1]["input"] == [f"{QUERY_EMBED_PREFIX}Hold the pad."]
    assert seen[1]["model"] == "Qwen3-Embedding-0.6B-Q8_0"


def test_embedding_defaults_point_at_the_utility_servers() -> None:
    cfg = LlmSettings()
    assert cfg.embedding_url == "http://127.0.0.1:8081/v1"
    assert cfg.rerank_url == "http://127.0.0.1:8082/v1"
    assert cfg.embedding_query_prefix == QUERY_EMBED_PREFIX


@pytest.mark.asyncio
async def test_reembed_replaces_raw_rows_and_keeps_a_miss(tmp_path) -> None:
    db = Database(tmp_path / "mp.db")
    db.replace_doctrine_doc(
        source="pad.md",
        title="Pad",
        classification="public",
        tags="",
        valid_until=None,
        content_sha256="abc",
        total_bytes=4,
        chunks=[{"heading": "Pad", "content": "Hold.", "embedding": [1.0, 0.0]}],
    )
    db.add_user_memory("pilot", "skip me", embedding=[1.0, 0.0])
    db.add_kg_fact("Kraken", "armed", embedding=[1.0, 0.0])
    db.add_kg_fact("OpsDiary", "landed", diary="lane", embedding=[1.0, 0.0])
    texts = {text for _, _, text in db.list_embedding_rows()}
    assert "Pad\n\nHold." in texts
    assert "Kraken: armed" in texts
    assert "landed" in texts
    assert "OpsDiary: landed" not in texts

    async def embed(batch: list[str]) -> list[list[float]]:
        return [[] if text == "skip me" else [0.0, 1.0, 0.0] for text in batch]

    counts = await reembed_stored(db, embed)
    assert counts == {"seen": 4, "updated": 3, "skipped": 1}
    dims = {
        text: int(
            db._conn.execute(
                {
                    "doctrine": "SELECT embed_dim FROM doctrine_chunks WHERE id = ?",
                    "memory": "SELECT embed_dim FROM user_memory WHERE id = ?",
                    "kg": "SELECT embed_dim FROM kg_facts WHERE id = ?",
                }[kind],
                (row_id,),
            ).fetchone()[0]
        )
        for kind, row_id, text in db.list_embedding_rows()
    }
    assert dims["skip me"] == 2
    assert dims["Pad\n\nHold."] == 3
    db.close()
