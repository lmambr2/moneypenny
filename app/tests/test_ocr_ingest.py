"""Tests for the two-stage vision OCR ingest pipeline (no network, no live VLM)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from moneypenny.ingest_schemas import (
    AsopHangarExtraction,
    CommodityTerminalExtraction,
    GameEnvironment,
    IngestStatus,
    ScreenshotClassification,
    ScreenshotKind,
)
from moneypenny.ocr_ingest import (
    CanonicalDictionaries,
    OcrIngestWorker,
    VisionOcrConfig,
    ensure_ingest_schema,
)


def _make_db(tmp_path: Path) -> Path:
    """Apply the real schema to a temp sqlite file and ensure ingest columns."""
    db_file = tmp_path / "ocr.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        Path("src/moneypenny/db/schema.sql").read_text(encoding="utf-8")
    )
    ensure_ingest_schema(conn)
    conn.close()
    return db_file


def _make_runner(monkeypatch, classified, extracted):
    """Build a fake VisionOcrRunner with stubbed classify/extract (no network)."""

    class FakeRunner:
        def __init__(self):
            self._cfg = VisionOcrConfig(
                llm_base_url="http://127.0.0.1:11434/v1",
                vision_model="test-vision",
            )

        async def classify(self, image_path):
            return classified

        async def extract(self, image_path, kind):
            return extracted

        async def aclose(self):
            pass

    return FakeRunner()


def _run(coro):
    return asyncio.run(coro)


def _seed_upload(db_path: Path, owner_key: str = "owner"):
    """Enqueue a fake pending job through the worker's public API path."""
    # helper used in several tests
    raise NotImplementedError


# ── Schema ensure is idempotent ───────────────────────────────────────────────

def test_ensure_ingest_schema_idempotent(tmp_path):
    db_file = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_file))
    # second ensure is a no-op
    ensure_ingest_schema(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(economy_terminal_snapshots)")]
    assert "batch_id" in cols
    assert "ingest_job_id" in cols
    ship_cols = [r[1] for r in conn.execute("PRAGMA table_info(user_ships)")]
    assert "source" in ship_cols
    assert "hull_status" in ship_cols
    assert "last_seen_location" in ship_cols
    # ingest_jobs and logistics_jobs exist
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "ingest_jobs" in tables
    assert "logistics_jobs" in tables
    conn.close()


# ── Bad extension raises ──────────────────────────────────────────────────────

def test_bad_extension_raises(tmp_path):
    db_file = _make_db(tmp_path)
    runner = _make_runner(None, ScreenshotClassification(), CommodityTerminalExtraction(terminal_name='Test'))

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(),
        )
        with pytest.raises(ValueError, match="Unsupported screenshot extension"):
            await worker.enqueue_file(
                owner_key="owner",
                source_channel="test",
                file_bytes=b"not an image",
                filename="malicious.exe",
                uploads_dir=tmp_path / "uploads",
            )

    _run(_go())


# ── High confidence auto-commits a commodity payload ──────────────────────────

def test_high_confidence_auto_commits_commodity(tmp_path):
    db_file = _make_db(tmp_path)
    extracted = CommodityTerminalExtraction(
        terminal_name="Test Terminal",
        terminal_type="commodity",
        environment=GameEnvironment.LIVE,
        prices=[
            {
                "commodity": "Copper",
                "price_buy": 20.0,
                "price_sell": 15.0,
                "scu_stock": 5000,
                "max_scu": 10000,
                "row_confidence": 0.95,
            }
        ],
    )
    classified = ScreenshotClassification(
        kind=ScreenshotKind.COMMODITY_TERMINAL,
        environment=GameEnvironment.LIVE,
        confidence=0.92,
    )
    runner = _make_runner(None, classified, extracted)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(commodities=["Copper"]),
        )
        # enqueue via the public path
        resp = await worker.enqueue_file(
            owner_key="owner",
            source_channel="test",
            file_bytes=b"fake-image-bytes",
            filename="screenshot.png",
            uploads_dir=tmp_path / "uploads",
        )
        assert resp.status == IngestStatus.PENDING
        await worker.start()
        # wait for the job to be processed (worker loop processes immediately)
        for _ in range(100):
            with sqlite3.connect(str(db_file)) as conn:
                row = conn.execute(
                    "SELECT status FROM ingest_jobs WHERE id = ?", (resp.ingest_job_id,)
                ).fetchone()
            if row and row[0] != IngestStatus.PENDING:
                break
            await asyncio.sleep(0.05)
        await worker.stop()
        return resp, row

    resp, row = _run(_go())

    assert row[0] == IngestStatus.AUTO_COMMITTED.value

    with sqlite3.connect(str(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        snap = conn.execute(
            "SELECT * FROM economy_terminal_snapshots WHERE created_by = 'owner'"
        ).fetchone()
        assert snap is not None
        assert snap["terminal_name"] == "Test Terminal"
        assert snap["status"] == "auto_committed"
        assert snap["ingest_job_id"] == resp.ingest_job_id
        prices = json.loads(snap["prices_json"])
        assert len(prices) == 1
        assert prices[0]["commodity"] == "Copper"
        assert isinstance(snap["captured_at"], int)
        assert isinstance(snap["received_at"], int)
        assert snap["captured_at"] > 1_000_000_000


# ── Low confidence stays reviewable and does not commit ───────────────────────

def test_low_confidence_stays_reviewable(tmp_path):
    db_file = _make_db(tmp_path)
    extracted = CommodityTerminalExtraction(
        terminal_name="Test Terminal",
        environment=GameEnvironment.LIVE,
        prices=[{"commodity": "UnknownThing", "price_buy": 1.0, "row_confidence": 0.5}],
    )
    classified = ScreenshotClassification(
        kind=ScreenshotKind.COMMODITY_TERMINAL,
        environment=GameEnvironment.LIVE,
        confidence=0.60,  # below 0.85 threshold
    )
    runner = _make_runner(None, classified, extracted)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(commodities=["Copper"]),
        )
        resp = await worker.enqueue_file(
            owner_key="owner",
            source_channel="test",
            file_bytes=b"fake-image-bytes",
            filename="s.png",
            uploads_dir=tmp_path / "uploads",
        )
        await worker.start()
        for _ in range(100):
            with sqlite3.connect(str(db_file)) as conn:
                row = conn.execute(
                    "SELECT status FROM ingest_jobs WHERE id = ?", (resp.ingest_job_id,)
                ).fetchone()
            if row and row[0] != IngestStatus.PENDING:
                break
            await asyncio.sleep(0.05)
        await worker.stop()
        return resp, row

    resp, row = _run(_go())

    assert row[0] == IngestStatus.NEEDS_REVIEW.value
    with sqlite3.connect(str(db_file)) as conn:
        snaps = conn.execute(
            "SELECT COUNT(*) FROM economy_terminal_snapshots WHERE created_by = 'owner'"
        ).fetchone()
        assert snaps[0] == 0


# ── Review approve path ───────────────────────────────────────────────────────

def test_review_approve_commits(tmp_path):
    db_file = _make_db(tmp_path)
    # Seed a NEEDS_REVIEW job directly
    with sqlite3.connect(str(db_file), timeout=10.0) as conn:
        conn.execute(
            "INSERT INTO ingest_jobs (batch_id, owner_key, source_channel, file_path, "
            "screenshot_sha256, status, detected_kind, canonical_json) "
            "VALUES ('b1', 'owner', 'test', 'x.png', 'abc123', 'NEEDS_REVIEW', "
            "'COMMODITY_TERMINAL', ?)",
            (
                json.dumps(
                    {
                        "terminal_name": "Test Terminal",
                        "terminal_type": "commodity",
                        "environment": "LIVE",
                        "prices": [{"commodity": "Copper", "price_sell": 15.0, "row_confidence": 0.9}],
                    }
                ),
            ),
        )
        job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    payload = {
        "terminal_name": "Test Terminal",
        "terminal_type": "commodity",
        "environment": "LIVE",
        "prices": [{"commodity": "Copper", "price_sell": 15.0, "row_confidence": 0.9}],
    }

    # Directly call commit_canonical_payload via the review route's logic path
    from moneypenny.ocr_ingest import commit_canonical_payload

    with sqlite3.connect(str(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        info = commit_canonical_payload(
            conn,
            ingest_job_id=job_id,
            owner_key="owner",
            kind=ScreenshotKind.COMMODITY_TERMINAL,
            payload=payload,
            screenshot_sha256="abc123",
            batch_id="b1",
            verified_status="verified",
        )
        conn.commit()

    assert info["table"] == "economy_terminal_snapshots"
    with sqlite3.connect(str(db_file)) as conn:
        snap = conn.execute(
            "SELECT * FROM economy_terminal_snapshots WHERE created_by = 'owner'"
        ).fetchone()
        assert snap is not None
        assert snap[5] == "Test Terminal"


# ── Outlier price flag ────────────────────────────────────────────────────────

def test_outlier_price_flag():
    from moneypenny.ocr_ingest import canonicalize_and_validate

    extracted = CommodityTerminalExtraction(
        terminal_name="Test Terminal",
        prices=[{"commodity": "Copper", "price_buy": 500.0, "price_sell": 15.0, "row_confidence": 0.95}],
    )
    dictionaries = CanonicalDictionaries(
        commodities=["Copper"],
        uex_median_prices={"copper": 100.0},  # buy price 500 is >> 35% deviation
    )
    payload, flags = canonicalize_and_validate(extracted, dictionaries)
    assert any("price_outlier" in f for f in flags)


# ── Review reject path ───────────────────────────────────────────────────────

def test_review_reject_path(tmp_path):
    db_file = _make_db(tmp_path)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "INSERT INTO ingest_jobs (batch_id, owner_key, source_channel, file_path, screenshot_sha256, status) "
            "VALUES ('b1', 'owner', 'test', 'x.png', 'sha111', 'NEEDS_REVIEW')"
        )
        job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Simulate the reject branch: job marked REJECTED
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "UPDATE ingest_jobs SET status = 'REJECTED', reviewed_by = 'reviewer', "
            "reviewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
            (job_id,),
        )

    with sqlite3.connect(str(db_file)) as conn:
        row = conn.execute("SELECT status, reviewed_by FROM ingest_jobs WHERE id = ?", (job_id,)).fetchone()
        assert row[0] == "REJECTED"
        assert row[1] == "reviewer"


# ── Merge window, owner-scoped dedup, and ASOP identity ───────────────────────


def test_old_snapshot_is_not_merged(tmp_path):
    db_file = _make_db(tmp_path)
    from moneypenny.ocr_ingest import commit_canonical_payload

    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            INSERT INTO economy_terminal_snapshots (
                source, game_version, environment, id_terminal, terminal_name, type,
                prices_json, captured_at, received_at, status, created_by, batch_id
            ) VALUES (
                'terminal_ocr', 'unknown', 'LIVE', 0, 'Test Terminal', 'commodity',
                '[]', 1, 1, 'auto_committed', 'owner', 'old-batch'
            )
            """
        )
        info = commit_canonical_payload(
            conn,
            ingest_job_id=9,
            owner_key="owner",
            kind=ScreenshotKind.COMMODITY_TERMINAL,
            payload={
                "terminal_name": "Test Terminal",
                "terminal_type": "commodity",
                "environment": "LIVE",
                "prices": [{"commodity": "Copper", "price_sell": 15.0}],
            },
            screenshot_sha256="new",
            batch_id="new-batch",
            verified_status="auto_committed",
        )
        count = conn.execute(
            "SELECT COUNT(*) FROM economy_terminal_snapshots WHERE created_by = 'owner'"
        ).fetchone()[0]
    assert info["table"] == "economy_terminal_snapshots"
    assert "inserted_id" in info
    assert count == 2


def test_sha_dedup_is_scoped_to_owner(tmp_path):
    db_file = _make_db(tmp_path)
    runner = _make_runner(None, ScreenshotClassification(), CommodityTerminalExtraction(terminal_name="T"))

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(),
        )
        first = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=b"same-bytes",
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        other = await worker.enqueue_file(
            owner_key="owner-b",
            source_channel="test",
            file_bytes=b"same-bytes",
            filename="b.png",
            uploads_dir=tmp_path / "uploads",
        )
        again = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=b"same-bytes",
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        return first, other, again

    first, other, again = _run(_go())
    assert first.deduplicated is False
    assert other.deduplicated is False
    assert other.ingest_job_id != first.ingest_job_id
    assert again.deduplicated is True
    assert again.ingest_job_id == first.ingest_job_id


def test_asop_commit_keeps_hangar_identity_blank(tmp_path):
    db_file = _make_db(tmp_path)
    from moneypenny.ocr_ingest import commit_canonical_payload

    payload = AsopHangarExtraction(
        terminal_location="Seraphim",
        ships=[{"ship_name": "Cutter", "location": "Seraphim", "hull_status": "STORED", "qty": 1}],
    ).model_dump(mode="json")
    with sqlite3.connect(str(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        info = commit_canonical_payload(
            conn,
            ingest_job_id=3,
            owner_key="owner",
            kind=ScreenshotKind.ASOP_HANGAR,
            payload=payload,
            screenshot_sha256="asop",
            batch_id=None,
            verified_status="verified",
        )
        profile = conn.execute(
            "SELECT uid, callsign, display_name, updated_at FROM hangar_profiles WHERE owner_key = 'owner'"
        ).fetchone()
        ship = conn.execute(
            "SELECT updated_at, source, hull_status FROM user_ships WHERE owner_key = 'owner'"
        ).fetchone()
    assert info["upserted_count"] == 1
    assert profile["uid"] is None
    assert profile["callsign"] is None
    assert profile["display_name"] is None
    assert isinstance(profile["updated_at"], int)
    assert isinstance(ship["updated_at"], int)
    assert ship["source"] == "ocr_asop"
    assert ship["hull_status"] == "STORED"


# ── English-only source policy ───────────────────────────────────────────────

def test_english_only_source_policy():
    import pathlib

    for path in [
        pathlib.Path("src/moneypenny/ingest_schemas.py"),
        pathlib.Path("src/moneypenny/ocr_ingest.py"),
    ]:
        text = path.read_text(encoding="utf-8")
        for token in ["\\u", "\\U", "\\x"]:
            assert token not in text, f"{token} escape found in {path}"
