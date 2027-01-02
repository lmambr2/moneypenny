"""Phase 3 tests for Hailo-10H /v1/rerank integration and silent local RRF fallback in rag.py."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from moneypenny.config import AppSettings, RagSettings, RightsSettings
from moneypenny.db.store import Database
from moneypenny.rag import DoctrineStore
from moneypenny.rights import Identity, RightsEvaluator, Role


def _seed_docs(db: Database) -> None:
    db.replace_doctrine_doc(
        source="ops/alpha.md",
        title="Alpha",
        classification="unclassified",
        tags="fleet",
        valid_until=None,
        content_sha256="aaa",
        total_bytes=100,
        chunks=[
            {
                "heading": "Alpha Escort",
                "content": "Escort wing jump protocol quantum staging vector alpha.",
            }
        ],
    )
    db.replace_doctrine_doc(
        source="ops/beta.md",
        title="Beta",
        classification="unclassified",
        tags="fleet",
        valid_until=None,
        content_sha256="bbb",
        total_bytes=100,
        chunks=[
            {
                "heading": "Beta Escort",
                "content": "Escort wing jump protocol quantum staging vector beta.",
            }
        ],
    )
    db.replace_doctrine_doc(
        source="ops/gamma.md",
        title="Gamma",
        classification="unclassified",
        tags="fleet",
        valid_until=None,
        content_sha256="ccc",
        total_bytes=100,
        chunks=[
            {
                "heading": "Gamma Escort",
                "content": "Escort wing jump protocol quantum staging vector gamma.",
            }
        ],
    )
    db.replace_doctrine_doc(
        source="black/classified-ops.md",
        title="Classified Strike",
        classification="classified",
        tags="classified",
        valid_until=None,
        content_sha256="ddd",
        total_bytes=100,
        chunks=[
            {
                "heading": "Black Site",
                "content": "Escort wing jump protocol quantum staging vector classified secret.",
            }
        ],
    )


@pytest.mark.asyncio
async def test_rag_rerank_uses_npu_hub_v1_rerank_and_reorders(tmp_path: Path) -> None:
    db = Database(tmp_path / "rag.db")
    _seed_docs(db)
    rights = RightsEvaluator(RightsSettings())
    member = Identity(source="ts_chat", uid="u1", name="Member", server_groups=("7",))

    # Baseline local RRF order
    baseline_store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=3),
        app_settings=AppSettings(npu_enabled=False),
    )
    baseline_hits = await baseline_store.search("escort wing jump protocol", member, top_k=3)
    assert len(baseline_hits) == 3
    baseline_sources = [h.payload["source"] for h in baseline_hits]

    # NPU reranker reverses order
    seen: list[tuple[str, dict[str, Any]]] = []

    async def rerank_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append((str(request.url), body))
        n = len(body["documents"])
        results = [
            {"index": i, "relevance_score": float(i + 1) / float(n)}
            for i in range(n)
        ]
        return httpx.Response(200, json={"results": results})

    client = httpx.AsyncClient(transport=httpx.MockTransport(rerank_handler))
    store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=3),
        app_settings=AppSettings(
            npu_enabled=True,
            npu_hub_url="http://127.0.0.1:18095",
            npu_timeout_s=1.0,
        ),
        npu_client=client,
    )
    try:
        reranked_hits = await store.search("escort wing jump protocol", member, top_k=3)
        reranked_sources = [h.payload["source"] for h in reranked_hits]
        assert reranked_sources == list(reversed(baseline_sources))
        assert len(seen) == 1
        assert seen[0][0] == "http://127.0.0.1:18095/v1/rerank"
        assert seen[0][1]["query"] == "escort wing jump protocol"
        assert seen[0][1]["top_n"] == 3
        assert len(seen[0][1]["documents"]) == 3
        # Rank isolation: classified doc MUST never be sent to NPU reranker for a member
        assert all("black/classified-ops" not in doc and "Black Site" not in doc for doc in seen[0][1]["documents"])
    finally:
        await client.aclose()
        await store.close()
        db.close()


@pytest.mark.asyncio
async def test_rag_rerank_skipped_when_npu_disabled(tmp_path: Path) -> None:
    db = Database(tmp_path / "rag.db")
    _seed_docs(db)
    rights = RightsEvaluator(RightsSettings())
    member = Identity(source="ts_chat", uid="u1", name="Member", server_groups=("7",))
    calls = 0

    async def fail_if_called(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called))
    store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=3),
        app_settings=AppSettings(npu_enabled=False, npu_hub_url="http://127.0.0.1:18095"),
        npu_client=client,
    )
    try:
        hits = await store.search("escort wing jump protocol", member, top_k=3)
        assert len(hits) == 3
        assert calls == 0
    finally:
        await client.aclose()
        db.close()


@pytest.mark.asyncio
async def test_rag_rerank_falls_back_to_local_rrf_on_timeout(tmp_path: Path) -> None:
    db = Database(tmp_path / "rag.db")
    _seed_docs(db)
    rights = RightsEvaluator(RightsSettings())
    admin = Identity(source="ts_chat", uid="u2", name="Admin", web_role=Role.ADMIN)

    baseline_store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=4),
        app_settings=AppSettings(npu_enabled=False),
    )
    expected = [h.payload["source"] for h in await baseline_store.search("escort wing jump protocol", admin, top_k=4)]
    assert len(expected) == 4

    async def slow_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, json={"results": [{"index": 3, "relevance_score": 1.0}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
    store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=4),
        app_settings=AppSettings(
            npu_enabled=True,
            npu_hub_url="http://127.0.0.1:18095",
            npu_timeout_s=0.05,
        ),
        npu_client=client,
    )
    try:
        actual = [h.payload["source"] for h in await store.search("escort wing jump protocol", admin, top_k=4)]
        assert actual == expected
    finally:
        await client.aclose()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "connect_error",
        "status_503",
        "invalid_json",
        "non_dict",
        "empty_results",
        "out_of_bounds_index",
        "bool_index",
        "string_index",
        "nan_score",
    ],
)
async def test_rag_rerank_degrades_silently_on_errors_and_malformed_responses(tmp_path: Path, mode: str) -> None:
    db = Database(tmp_path / "rag.db")
    _seed_docs(db)
    rights = RightsEvaluator(RightsSettings())
    member = Identity(source="ts_chat", uid="u1", name="Member", server_groups=("7",))

    baseline_store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=3),
        app_settings=AppSettings(npu_enabled=False),
    )
    expected = [h.payload["source"] for h in await baseline_store.search("escort wing jump protocol", member, top_k=3)]

    async def bad_handler(_request: httpx.Request) -> httpx.Response:
        if mode == "connect_error":
            raise httpx.ConnectError("hailo-usb-hub offline")
        if mode == "status_503":
            return httpx.Response(503, text="restarting")
        if mode == "invalid_json":
            return httpx.Response(200, content=b"{not-json", headers={"content-type": "application/json"})
        if mode == "non_dict":
            return httpx.Response(200, json=[1, 2, 3])
        if mode == "empty_results":
            return httpx.Response(200, json={"results": []})
        if mode == "out_of_bounds_index":
            return httpx.Response(200, json={"results": [{"index": 99, "relevance_score": 0.9}]})
        if mode == "bool_index":
            return httpx.Response(200, json={"results": [{"index": True, "relevance_score": 0.9}]})
        if mode == "string_index":
            return httpx.Response(200, json={"results": [{"index": "0", "relevance_score": 0.9}]})
        return httpx.Response(
            200,
            content=b'{"results":[{"index":0,"relevance_score":NaN}]}',
            headers={"content-type": "application/json"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(bad_handler))
    store = DoctrineStore(
        tmp_path / "doctrine",
        db,
        rights,
        RagSettings(top_k=3),
        app_settings=AppSettings(
            npu_enabled=True,
            npu_hub_url="http://127.0.0.1:18095/v1",
            npu_timeout_s=0.5,
        ),
        npu_client=client,
    )
    try:
        actual = [h.payload["source"] for h in await store.search("escort wing jump protocol", member, top_k=3)]
        assert actual == expected
    finally:
        await client.aclose()
        db.close()


def test_app_settings_npu_fields_roundtrip_sqlite(tmp_path: Path) -> None:
    db = Database(tmp_path / "settings.db")
    try:
        defaults = db.get_settings()
        assert defaults.npu_enabled is False
        assert defaults.npu_hub_url == "http://127.0.0.1:18095"
        assert defaults.npu_timeout_s == 5.0
        assert defaults.duplex_audit_tap_enabled is False

        updated = defaults.model_copy(
            update={
                "npu_enabled": True,
                "npu_hub_url": "http://127.0.0.1:18096",
                "npu_timeout_s": 1.5,
                "duplex_audit_tap_enabled": True,
            }
        )
        db.save_settings(updated)
        loaded = db.get_settings()
        assert loaded.npu_enabled is True
        assert loaded.npu_hub_url == "http://127.0.0.1:18096"
        assert loaded.npu_timeout_s == 1.5
        assert loaded.duplex_audit_tap_enabled is True
    finally:
        db.close()
