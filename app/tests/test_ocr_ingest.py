"""Tests for the two-stage vision OCR ingest pipeline (no network, no live VLM)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

import moneypenny.ocr_ingest as ocr_ingest
from moneypenny.db.store import Database, ensure_ingest_schema
from moneypenny.economy import plan_wing_composition
from moneypenny.ingest_schemas import (
    AsopHangarExtraction,
    CommodityTerminalExtraction,
    ContractHaulingExtraction,
    GameEnvironment,
    IngestReviewDecision,
    IngestStatus,
    RefineryOrderExtraction,
    ScreenshotClassification,
    ScreenshotKind,
)
from moneypenny.ocr_ingest import (
    CanonicalDictionaries,
    OcrIngestWorker,
    VisionOcrConfig,
    VisionOcrRunner,
    _encode_image_for_vlm,
    _normalize_base_v1,
    _snap_refinery_method,
    apply_ingest_review,
    canonicalize_and_validate,
    commit_canonical_payload,
)

_APP_DIR = Path(__file__).resolve().parents[1]
_SCHEMA_PATH = _APP_DIR / "src" / "moneypenny" / "db" / "schema.sql"
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _make_db(tmp_path: Path) -> Path:
    """Apply the real schema to a temp sqlite file and ensure ingest columns."""
    db_file = tmp_path / "ocr.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
        ensure_ingest_schema(conn)
        conn.commit()
    finally:
        conn.close()
    return db_file


def _make_runner(classified, extracted):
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


async def _wait_for_terminal_status(db_file: Path, job_id: int) -> str:
    for _ in range(100):
        conn = sqlite3.connect(str(db_file))
        try:
            row = conn.execute("SELECT status FROM ingest_jobs WHERE id = ?", (job_id,)).fetchone()
        finally:
            conn.close()
        if row and row[0] not in (IngestStatus.PENDING.value, IngestStatus.PROCESSING.value):
            return str(row[0])
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out waiting for ingest_job_id={job_id}")


# ── Schema ensure is idempotent ───────────────────────────────────────────────


def test_ensure_ingest_schema_idempotent(tmp_path):
    db_file = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_file))
    try:
        ensure_ingest_schema(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(economy_terminal_snapshots)")]
        assert "batch_id" in cols
        assert "ingest_job_id" in cols
        ship_cols = [r[1] for r in conn.execute("PRAGMA table_info(user_ships)")]
        assert "source" in ship_cols
        assert "hull_status" in ship_cols
        assert "last_seen_location" in ship_cols
        logistics_cols = [r[1] for r in conn.execute("PRAGMA table_info(logistics_jobs)")]
        assert "max_box_size_scu" in logistics_cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "ingest_jobs" in tables
        assert "logistics_jobs" in tables
    finally:
        conn.close()


# ── Bad extension raises ──────────────────────────────────────────────────────


def test_bad_extension_raises(tmp_path):
    db_file = _make_db(tmp_path)
    runner = _make_runner(ScreenshotClassification(), CommodityTerminalExtraction(terminal_name="Test"))

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=CanonicalDictionaries,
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
    runner = _make_runner(classified, extracted)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(commodities=["Copper"]),
        )
        resp = await worker.enqueue_file(
            owner_key="owner",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="screenshot.png",
            uploads_dir=tmp_path / "uploads",
        )
        assert resp.status == IngestStatus.PENDING
        await worker.start()
        try:
            final_status = await _wait_for_terminal_status(db_file, resp.ingest_job_id)
        finally:
            await worker.stop()
        return resp, final_status

    resp, final_status = _run(_go())
    assert final_status == IngestStatus.AUTO_COMMITTED.value

    db = Database(db_file)
    try:
        snaps = db.list_terminal_snapshots("Copper", limit=5)
        assert len(snaps) == 1
        snap = snaps[0]
        assert snap["terminal_name"] == "Test Terminal"
        assert snap["status"] == "auto_committed"
        assert snap["snap_type"] == "commodity"
        assert snap["ingest_job_id"] == resp.ingest_job_id
        assert len(snap["prices"]) == 1
        assert snap["prices"][0]["commodity"] == "Copper"
        assert isinstance(snap["captured_at"], int)
        assert snap["captured_at"] > 1_000_000_000
    finally:
        db.close()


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
        confidence=0.60,
    )
    runner = _make_runner(classified, extracted)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=lambda: CanonicalDictionaries(commodities=["Copper"]),
        )
        resp = await worker.enqueue_file(
            owner_key="owner",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="s.png",
            uploads_dir=tmp_path / "uploads",
        )
        await worker.start()
        try:
            final_status = await _wait_for_terminal_status(db_file, resp.ingest_job_id)
        finally:
            await worker.stop()
        return final_status

    assert _run(_go()) == IngestStatus.NEEDS_REVIEW.value
    db = Database(db_file)
    try:
        assert db.list_terminal_snapshots(limit=5) == []
    finally:
        db.close()


# ── Snapshot visibility & merge window ────────────────────────────────────────


def test_snapshot_visibility_and_merge_preserves_access(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        db.insert_terminal_snapshot(
            source="web_upload",
            terminal_name="Seraphim Station",
            prices=[{"commodity": "Gold", "price_sell": 6100.0}],
            created_by="pilot",
        )
        with db._lock:
            commit_canonical_payload(
                db._conn,
                ingest_job_id=42,
                owner_key="pilot",
                kind=ScreenshotKind.COMMODITY_TERMINAL,
                payload={
                    "terminal_name": "Seraphim Station",
                    "terminal_type": "commodity",
                    "environment": "LIVE",
                    "prices": [{"commodity": "Copper", "price_sell": 1600.0}],
                },
                screenshot_sha256="sha-merge",
                batch_id="batch-1",
                verified_status="verified",
            )
            db._conn.commit()
        snaps = db.list_terminal_snapshots(limit=5)
        assert len(snaps) == 1
        assert snaps[0]["status"] == "verified"
        assert {p["commodity"] for p in snaps[0]["prices"]} == {"Gold", "Copper"}
    finally:
        db.close()


def test_old_snapshot_is_not_merged(tmp_path):
    db_file = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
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
    finally:
        conn.close()
    assert info["table"] == "economy_terminal_snapshots"
    assert "inserted_id" in info
    assert count == 2


# ── Outlier price flag & UEX median cache ─────────────────────────────────────


def test_outlier_price_flag_and_cached_medians(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        db.cache_set(
            "uex",
            "uex_commodity:copper",
            [
                {"commodity_name": "Copper", "price_buy": 95.0, "price_sell": 100.0},
                {"commodity_name": "Copper", "price_buy": 105.0, "price_sell": 100.0},
            ],
            ttl_seconds=3600,
        )
        db.cache_set(
            "uex",
            "uex_commodity:expired_ore",
            [{"commodity_name": "Expired", "price_buy": 50.0}],
            ttl_seconds=-10,
        )
        medians = db.cached_uex_median_prices()
        assert medians == {"copper": 100.0}
    finally:
        db.close()

    extracted = CommodityTerminalExtraction(
        terminal_name="Test Terminal",
        prices=[{"commodity": "Copper", "price_buy": 500.0, "price_sell": 15.0, "row_confidence": 0.95}],
    )
    dictionaries = CanonicalDictionaries(
        commodities=["Copper"],
        uex_median_prices=medians,
    )
    _payload, flags = canonicalize_and_validate(extracted, dictionaries)
    assert any("price_outlier" in f for f in flags)


# ── Refinery order & contract hauling commits ─────────────────────────────────


def test_refinery_method_snapping_and_order_commit(tmp_path):
    dicts = CanonicalDictionaries()
    assert _snap_refinery_method("dinyx", dicts.refinery_methods) == ("Dinyx Solventation", True)
    assert _snap_refinery_method("Dinyx Solventation", dicts.refinery_methods) == ("Dinyx Solventation", True)
    assert _snap_refinery_method("Cormack Method", dicts.refinery_methods) == ("Cormack Method", True)
    assert _snap_refinery_method("thermonatic", dicts.refinery_methods) == ("Thermonatic Deposition", True)

    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        user = db.create_user("miner1", "StrongPass123!", role="member", ts_nickname="Maverick")
        payload = RefineryOrderExtraction(
            station_name="CRU-L1",
            orders=[
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 32.0,
                    "fee_auec": 2720.0,
                    "ready_for_pickup": True,
                }
            ],
        ).model_dump(mode="json")
        with db._lock:
            info = commit_canonical_payload(
                db._conn,
                ingest_job_id=11,
                owner_key=user["id"],
                kind=ScreenshotKind.REFINERY_ORDER,
                payload=payload,
                screenshot_sha256="ref-sha",
                batch_id=None,
                verified_status="verified",
            )
            db._conn.commit()
        assert info["table"] == "work_orders"
        assert len(info["created_logistics_jobs"]) == 1

        orders = db.list_work_orders(limit=5)
        assert len(orders) == 1
        assert isinstance(orders[0]["lines"], list)
        assert orders[0]["lines"][0]["ore_type"] == "Quantanium"
        assert orders[0]["created_by"] == "Maverick"

        jobs = db.list_logistics_jobs(limit=5)
        assert len(jobs) == 1
        assert jobs[0]["job_type"] == "REFINERY_PICKUP"
        assert jobs[0]["created_by"] == "Maverick"
    finally:
        db.close()


def test_contract_hauling_commit_persists_max_box_size(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        payload = ContractHaulingExtraction(
            title="Supply Run: Medical Supplies",
            commodity="Medical Supplies",
            qty_scu=24.0,
            origin_terminal="Everus Harbor",
            destination_terminal="Lorville CBD",
            payout_auec=45000.0,
            max_box_size_scu=4.0,
            notes="Direct contract",
        ).model_dump(mode="json")
        with db._lock:
            info = commit_canonical_payload(
                db._conn,
                ingest_job_id=12,
                owner_key="hauler",
                kind=ScreenshotKind.CONTRACT_HAULING,
                payload=payload,
                screenshot_sha256="haul-sha",
                batch_id=None,
                verified_status="auto_committed",
            )
            db._conn.commit()
        assert info["table"] == "logistics_jobs"
        jobs = db.list_logistics_jobs(limit=5)
        assert len(jobs) == 1
        assert jobs[0]["job_type"] == "COMMODITY_HAUL"
        assert jobs[0]["max_box_size_scu"] == 4.0
        assert jobs[0]["payout_auec"] == 45000.0
    finally:
        db.close()


# ── SHA dedup & FAILED retry ──────────────────────────────────────────────────


def test_sha_dedup_owner_scoped_and_retries_failed(tmp_path):
    db_file = _make_db(tmp_path)
    runner = _make_runner(ScreenshotClassification(), CommodityTerminalExtraction(terminal_name="T"))

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=CanonicalDictionaries,
        )
        first = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        other = await worker.enqueue_file(
            owner_key="owner-b",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="b.png",
            uploads_dir=tmp_path / "uploads",
        )
        again = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        worker._mark_job(first.ingest_job_id, status=IngestStatus.FAILED, error_message="VLM timeout")
        retried = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="retry",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        return first, other, again, retried

    first, other, again, retried = _run(_go())
    assert first.deduplicated is False
    assert other.deduplicated is False
    assert other.ingest_job_id != first.ingest_job_id
    assert again.deduplicated is True
    assert again.ingest_job_id == first.ingest_job_id
    assert retried.deduplicated is False
    assert retried.ingest_job_id == first.ingest_job_id
    assert retried.status == IngestStatus.PENDING


# ── ASOP hangar identity, normalization, aggregation, and qty update ──────────


def test_asop_commit_keeps_unmatched_identity_blank(tmp_path):
    db_file = _make_db(tmp_path)
    payload = AsopHangarExtraction(
        terminal_location="Seraphim",
        ships=[{"ship_name": "Cutter", "location": "Seraphim", "hull_status": "STORED", "qty": 1}],
    ).model_dump(mode="json")
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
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
    finally:
        conn.close()
    assert info["upserted_count"] == 1
    assert profile["uid"] is None
    assert profile["callsign"] is None
    assert profile["display_name"] is None
    assert isinstance(profile["updated_at"], int)
    assert isinstance(ship["updated_at"], int)
    assert ship["source"] == "ocr_asop"
    assert ship["hull_status"] == "STORED"


def test_asop_commit_normalizes_aggregates_and_matches_crew(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        user = db.create_user("wingman", "StrongPass123!", role="member", ts_nickname="Viper")
        payload_two = AsopHangarExtraction(
            terminal_location="Seraphim Station",
            ships=[
                {"ship_name": "F7C-M Super Hornet", "hull_status": "STORED", "qty": 1},
                {"ship_name": "F7C-M Super Hornet", "hull_status": "CLAIMABLE", "qty": 1},
            ],
        ).model_dump(mode="json")
        with db._lock:
            commit_canonical_payload(
                db._conn,
                ingest_job_id=20,
                owner_key=user["id"],
                kind=ScreenshotKind.ASOP_HANGAR,
                payload=payload_two,
                screenshot_sha256="asop-1",
                batch_id=None,
                verified_status="verified",
            )
            db._conn.commit()
        fleet = db.list_fleet()
        assert len(fleet) == 1
        assert fleet[0]["ship_id"] == "f7c_m_super_hornet"
        assert fleet[0]["qty"] == 2
        assert fleet[0]["owner_name"] == "Viper"

        wing = plan_wing_composition(db, "combat", online_nicknames=["Viper"])
        assert wing["online_matched"] is True
        assert wing["assignments"][0]["pilot"] == "Viper"

        # Decrease qty on subsequent ASOP capture
        payload_one = AsopHangarExtraction(
            terminal_location="Seraphim Station",
            ships=[{"ship_name": "F7C-M Super Hornet", "hull_status": "STORED", "qty": 1}],
        ).model_dump(mode="json")
        with db._lock:
            commit_canonical_payload(
                db._conn,
                ingest_job_id=21,
                owner_key=user["id"],
                kind=ScreenshotKind.ASOP_HANGAR,
                payload=payload_one,
                screenshot_sha256="asop-2",
                batch_id=None,
                verified_status="verified",
            )
            db._conn.commit()
        assert db.list_fleet()[0]["qty"] == 1
    finally:
        db.close()


# ── VisionOcrRunner URL normalization, 400 fallback & crash recovery ──────────


def test_runner_normalizes_v1_and_falls_back_on_400(tmp_path):
    assert _normalize_base_v1("http://127.0.0.1:11434") == "http://127.0.0.1:11434/v1"
    assert _normalize_base_v1("http://127.0.0.1:11434/v1/") == "http://127.0.0.1:11434/v1"

    img_path = tmp_path / "shot.png"
    img_path.write_bytes(_PNG_1X1)
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": "json_schema unsupported"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '```json\n'
                                '{"kind": "ASOP_HANGAR", "environment": "LIVE", "confidence": 0.91}\n'
                                '```'
                            )
                        }
                    }
                ]
            },
        )

    async def _go():
        client = httpx.AsyncClient(
            base_url=_normalize_base_v1("http://127.0.0.1:11434"),
            transport=httpx.MockTransport(handler),
        )
        try:
            runner = VisionOcrRunner(
                VisionOcrConfig(llm_base_url="http://127.0.0.1:11434", vision_model="vision-test"),
                client=client,
            )
            return await runner.classify(img_path)
        finally:
            await client.aclose()

    cls = _run(_go())
    assert cls.kind == ScreenshotKind.ASOP_HANGAR
    assert cls.confidence == 0.91
    assert len(seen_payloads) == 2
    schema = seen_payloads[0]["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert "response_format" not in seen_payloads[1]


def test_corrupt_image_marks_failed_and_stale_processing_recovers(tmp_path):
    db_file = _make_db(tmp_path)
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    bad_img = uploads_dir / "bad.png"
    bad_img.write_bytes(b"not-a-real-png-header")

    async def _go():
        runner = VisionOcrRunner(
            VisionOcrConfig(llm_base_url="http://127.0.0.1:11434", vision_model="vision-test")
        )
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=CanonicalDictionaries,
        )
        # Seed a stale PROCESSING job directly to verify startup recovery
        with worker._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, status)
                VALUES ('owner', 'test', ?, 'badsha', 'PROCESSING')
                """,
                (str(bad_img),),
            )
            job_id = int(cur.lastrowid or 0)
        await worker.start()
        try:
            final_status = await _wait_for_terminal_status(db_file, job_id)
        finally:
            await worker.stop()
        return job_id, final_status

    job_id, final_status = _run(_go())
    assert final_status == IngestStatus.FAILED.value
    conn = sqlite3.connect(str(db_file))
    try:
        err = conn.execute("SELECT error_message FROM ingest_jobs WHERE id = ?", (job_id,)).fetchone()[0]
        assert "Invalid or unsupported image file header" in err
    finally:
        conn.close()


# ── English-only source policy ───────────────────────────────────────────────


def test_english_only_source_policy():
    cjk_re = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f]")
    esc_re = re.compile(r"\\u([0-9a-fA-F]{4})|\\u\{([0-9a-fA-F]{4,6})\}")
    for path in (
        _APP_DIR / "src" / "moneypenny" / "ingest_schemas.py",
        _APP_DIR / "src" / "moneypenny" / "ocr_ingest.py",
    ):
        text = path.read_text(encoding="utf-8")
        decoded = esc_re.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), text)
        assert not cjk_re.search(decoded), f"Non-English CJK characters found in {path}"


def test_encode_rejects_oversized_dimensions_before_decode(tmp_path, monkeypatch):
    img_path = tmp_path / "huge.png"
    img_path.write_bytes(_PNG_1X1)
    decoded = {"called": False}

    class Huge:
        size = (13_000, 13_000)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeImage:
        class DecompressionBombError(Exception):
            pass

        @staticmethod
        def open(*_args, **_kwargs):
            return Huge()

    class FakeOps:
        @staticmethod
        def exif_transpose(img):
            decoded["called"] = True
            raise AssertionError("pixel decode should not run")

    monkeypatch.setattr(ocr_ingest, "Image", FakeImage, raising=False)
    monkeypatch.setattr(ocr_ingest, "ImageOps", FakeOps, raising=False)
    with pytest.raises(ValueError, match="dimensions are not allowed"):
        _encode_image_for_vlm(img_path, max_edge_px=768)
    assert decoded["called"] is False


def test_failed_retry_clears_stale_extraction(tmp_path):
    db_file = _make_db(tmp_path)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=_make_runner(
                ScreenshotClassification(),
                CommodityTerminalExtraction(terminal_name="Test"),
            ),
            dictionaries_provider=CanonicalDictionaries,
        )
        first = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        worker._mark_job(
            first.ingest_job_id,
            status=IngestStatus.FAILED,
            kind=ScreenshotKind.COMMODITY_TERMINAL,
            raw_json='{"stale": true}',
            canonical_json='{"stale": true}',
            error_message="boom",
        )
        await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="retry",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=tmp_path / "uploads",
        )
        with worker._connect() as conn:
            return dict(
                conn.execute(
                    """
                    SELECT status, detected_kind, raw_json, canonical_json, error_message
                    FROM ingest_jobs WHERE id = ?
                    """,
                    (first.ingest_job_id,),
                ).fetchone()
            )

    row = _run(_go())
    assert row["status"] == IngestStatus.PENDING.value
    assert row["detected_kind"] is None
    assert row["raw_json"] is None
    assert row["canonical_json"] is None
    assert row["error_message"] is None


def test_bad_magic_is_rejected_before_disk(tmp_path):
    db_file = _make_db(tmp_path)
    uploads = tmp_path / "uploads"

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=_make_runner(
                ScreenshotClassification(),
                CommodityTerminalExtraction(terminal_name="Test"),
            ),
            dictionaries_provider=CanonicalDictionaries,
        )
        with pytest.raises(ValueError, match="image file header"):
            await worker.enqueue_file(
                owner_key="owner",
                source_channel="test",
                file_bytes=b"not-a-real-png-but-long-enough",
                filename="fake.png",
                uploads_dir=uploads,
            )

    _run(_go())
    assert not uploads.exists() or list(uploads.iterdir()) == []


def test_refinery_and_hauling_commits_do_not_duplicate(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        user = db.create_user("miner1", "StrongPass123!", role="member", ts_nickname="Maverick")
        refinery = RefineryOrderExtraction(
            station_name="CRU-L1",
            orders=[
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 32.0,
                    "ready_for_pickup": True,
                }
            ],
        ).model_dump(mode="json")
        hauling = ContractHaulingExtraction(
            title="Copper run",
            commodity="Copper",
            qty_scu=8,
            origin_terminal="Area18",
            destination_terminal="Lorville",
            payout_auec=12000,
        ).model_dump(mode="json")
        with db._lock:
            for _ in range(2):
                commit_canonical_payload(
                    db._conn,
                    ingest_job_id=11,
                    owner_key=user["id"],
                    kind=ScreenshotKind.REFINERY_ORDER,
                    payload=refinery,
                    screenshot_sha256="ref-sha",
                    batch_id=None,
                    verified_status="verified",
                )
                commit_canonical_payload(
                    db._conn,
                    ingest_job_id=12,
                    owner_key=user["id"],
                    kind=ScreenshotKind.CONTRACT_HAULING,
                    payload=hauling,
                    screenshot_sha256="haul-sha",
                    batch_id=None,
                    verified_status="verified",
                )
            db._conn.commit()
            orders = db._conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]
            jobs = db._conn.execute("SELECT COUNT(*) FROM logistics_jobs").fetchone()[0]
        assert orders == 1
        assert jobs == 2
    finally:
        db.close()


def test_asop_reuses_callsign_slug_profile(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        user = db.create_user("wingman", "StrongPass123!", role="member", ts_nickname="Viper")
        with db._lock:
            db._conn.execute(
                """
                INSERT INTO hangar_profiles (owner_key, callsign, display_name, updated_at)
                VALUES ('viper', 'Viper', 'Viper', 1)
                """
            )
            commit_canonical_payload(
                db._conn,
                ingest_job_id=30,
                owner_key=user["id"],
                kind=ScreenshotKind.ASOP_HANGAR,
                payload=AsopHangarExtraction(
                    terminal_location="Seraphim",
                    ships=[{"ship_name": "Cutter", "hull_status": "STORED", "qty": 1}],
                ).model_dump(mode="json"),
                screenshot_sha256="asop-slug",
                batch_id=None,
                verified_status="verified",
            )
            db._conn.commit()
            ship_owner = db._conn.execute("SELECT owner_key FROM user_ships").fetchone()[0]
            profile_keys = {
                row[0] for row in db._conn.execute("SELECT owner_key FROM hangar_profiles")
            }
        assert ship_owner == "viper"
        assert user["id"] not in profile_keys
    finally:
        db.close()


def test_approve_canonicalizes_before_commit(tmp_path):
    db_file = _make_db(tmp_path)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=_make_runner(
                ScreenshotClassification(),
                CommodityTerminalExtraction(terminal_name="Test"),
            ),
            dictionaries_provider=CanonicalDictionaries,
        )
        payload = RefineryOrderExtraction(
            station_name="CRU-L1",
            orders=[{"ore_type": "Quantanium", "method": "dinyx", "yield_scu": 4.0}],
        ).model_dump(mode="json")
        with worker._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ingest_jobs (
                    owner_key, source_channel, file_path, screenshot_sha256, status,
                    detected_kind, canonical_json
                )
                VALUES ('owner', 'test', 'x.png', 'sha', 'NEEDS_REVIEW', 'REFINERY_ORDER', ?)
                """,
                (json.dumps(payload),),
            )
            job_id = int(cur.lastrowid or 0)
        result = await apply_ingest_review(
            worker,
            job_id,
            IngestReviewDecision(action="approve"),
            "analyst",
        )
        with worker._connect() as conn:
            stored = conn.execute(
                "SELECT canonical_json FROM ingest_jobs WHERE id = ?", (job_id,)
            ).fetchone()[0]
            lines = conn.execute("SELECT lines_json FROM work_orders").fetchone()[0]
        return result, stored, lines

    result, stored, lines = _run(_go())
    assert result["status"] == IngestStatus.VERIFIED
    assert "Dinyx Solventation" in stored
    assert "Dinyx Solventation" in lines


def test_update_config_keeps_the_same_client():
    async def _go():
        runner = VisionOcrRunner(
            VisionOcrConfig(llm_base_url="http://127.0.0.1:11434", vision_model="vision-a")
        )
        try:
            original = runner._client
            runner.update_config(
                VisionOcrConfig(
                    llm_base_url="http://127.0.0.1:11435",
                    vision_model="vision-b",
                    llm_api_key="rotated",
                )
            )
            assert runner._client is original
            assert runner._cfg.vision_model == "vision-b"
            assert runner._cfg.llm_api_key == "rotated"
        finally:
            await runner.aclose()

    _run(_go())


def test_connect_busy_timeout_matches_sqlite_timeout(tmp_path):
    worker = OcrIngestWorker(
        db_path=_make_db(tmp_path),
        runner=_make_runner(
            ScreenshotClassification(),
            CommodityTerminalExtraction(terminal_name="Test"),
        ),
        dictionaries_provider=CanonicalDictionaries,
    )
    with worker._connect() as conn:
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert timeout == 30000


def test_multi_order_refinery_preserved_updates_on_merge_and_iso_timestamps(tmp_path):
    db_file = _make_db(tmp_path)
    db = Database(db_file)
    try:
        user = db.create_user("refiner", "StrongPass123!", role="member", ts_nickname="Silo")
        initial = RefineryOrderExtraction(
            station_name="CRU-L1",
            orders=[
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 16.0,
                    "ready_for_pickup": False,
                },
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 24.0,
                    "ready_for_pickup": True,
                },
            ],
        ).model_dump(mode="json")
        updated = RefineryOrderExtraction(
            station_name="CRU-L1",
            orders=[
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 18.0,
                    "ready_for_pickup": True,
                },
                {
                    "ore_type": "Quantanium",
                    "method": "Dinyx Solventation",
                    "yield_scu": 24.0,
                    "ready_for_pickup": True,
                },
            ],
        ).model_dump(mode="json")
        haul_v1 = ContractHaulingExtraction(
            title="Medical Supply Run",
            commodity="Medical Supplies",
            qty_scu=10.0,
            origin_terminal="Everus Harbor",
            destination_terminal="Lorville CBD",
            payout_auec=20000.0,
        ).model_dump(mode="json")
        haul_v2 = ContractHaulingExtraction(
            title="Medical Supply Run",
            commodity="Medical Supplies",
            qty_scu=12.0,
            origin_terminal="Everus Harbor",
            destination_terminal="Lorville CBD",
            payout_auec=25000.0,
        ).model_dump(mode="json")

        with db._lock:
            commit_canonical_payload(
                db._conn,
                ingest_job_id=50,
                owner_key=user["id"],
                kind=ScreenshotKind.REFINERY_ORDER,
                payload=initial,
                screenshot_sha256="ref-multi-1",
                batch_id=None,
                verified_status="auto_committed",
            )
            assert db._conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0] == 2
            assert (
                db._conn.execute(
                    "SELECT COUNT(*) FROM logistics_jobs WHERE job_type = 'REFINERY_PICKUP'"
                ).fetchone()[0]
                == 1
            )

            commit_canonical_payload(
                db._conn,
                ingest_job_id=50,
                owner_key=user["id"],
                kind=ScreenshotKind.REFINERY_ORDER,
                payload=updated,
                screenshot_sha256="ref-multi-2",
                batch_id=None,
                verified_status="verified",
            )
            wo_rows = db._conn.execute(
                "SELECT id, qty, lines_json FROM work_orders ORDER BY id ASC"
            ).fetchall()
            assert len(wo_rows) == 2
            assert wo_rows[0]["qty"] == 18
            assert json.loads(wo_rows[0]["lines_json"])[0]["ready_for_pickup"] is True
            assert wo_rows[1]["qty"] == 24
            assert (
                db._conn.execute(
                    "SELECT COUNT(*) FROM logistics_jobs WHERE job_type = 'REFINERY_PICKUP'"
                ).fetchone()[0]
                == 2
            )

            commit_canonical_payload(
                db._conn,
                ingest_job_id=51,
                owner_key=user["id"],
                kind=ScreenshotKind.CONTRACT_HAULING,
                payload=haul_v1,
                screenshot_sha256="haul-1",
                batch_id=None,
                verified_status="auto_committed",
            )
            merge_info = commit_canonical_payload(
                db._conn,
                ingest_job_id=52,
                owner_key=user["id"],
                kind=ScreenshotKind.CONTRACT_HAULING,
                payload=haul_v2,
                screenshot_sha256="haul-2",
                batch_id=None,
                verified_status="verified",
            )
            db._conn.commit()
            assert merge_info["deduplicated"] is True
            haul_rows = db._conn.execute(
                "SELECT qty_scu, payout_auec, created_at FROM logistics_jobs WHERE job_type = 'COMMODITY_HAUL'"
            ).fetchall()
            assert len(haul_rows) == 1
            assert haul_rows[0]["qty_scu"] == 12.0
            assert haul_rows[0]["payout_auec"] == 25000.0
            ts = str(haul_rows[0]["created_at"])
            assert "T" in ts and ts.endswith("Z")
    finally:
        db.close()


def test_reject_blob_pruning_respects_live_refs_and_path_containment(tmp_path):
    db_file = _make_db(tmp_path)
    uploads = tmp_path / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    outside_blob = outside / "shaext.png"
    outside_blob.write_bytes(_PNG_1X1)

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=_make_runner(
                ScreenshotClassification(),
                CommodityTerminalExtraction(terminal_name="Test"),
            ),
            dictionaries_provider=CanonicalDictionaries,
        )
        j1 = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=uploads,
        )
        j2 = await worker.enqueue_file(
            owner_key="owner-b",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="b.png",
            uploads_dir=uploads,
        )
        blob = uploads / f"{j1.screenshot_sha256}.png"
        assert blob.exists()
        worker._mark_job(j1.ingest_job_id, status=IngestStatus.NEEDS_REVIEW)
        worker._mark_job(j2.ingest_job_id, status=IngestStatus.NEEDS_REVIEW)

        # Rejecting j1 keeps the blob because j2 is still non-REJECTED.
        await apply_ingest_review(worker, j1.ingest_job_id, IngestReviewDecision(action="reject"), "analyst")
        assert blob.exists()

        # Rejecting j2 removes the now-unreferenced blob inside uploads_dir.
        await apply_ingest_review(worker, j2.ingest_job_id, IngestReviewDecision(action="reject"), "analyst")
        assert not blob.exists()

        # Rejecting a job pointing outside allowed upload roots refuses to unlink.
        with worker._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, status)
                VALUES ('owner-c', 'test', ?, 'shaext', 'NEEDS_REVIEW')
                """,
                (str(outside_blob),),
            )
            outside_id = int(cur.lastrowid or 0)
        await apply_ingest_review(worker, outside_id, IngestReviewDecision(action="reject"), "analyst")
        assert outside_blob.exists()

    _run(_go())


def test_vision_ocr_runner_mock_http_and_400_fallback(tmp_path: Path) -> None:
    from PIL import Image

    img_path = tmp_path / "kiosk.png"
    Image.new("RGB", (64, 48), color=(20, 40, 60)).save(img_path, format="PNG")

    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
            # Stage 1 classify succeeds directly with structured response_format
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "kind": "COMMODITY_TERMINAL",
                                        "environment": "LIVE",
                                        "confidence": 0.94,
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        if len(seen_payloads) == 2:
            # Stage 2 extract triggers HTTP 400 when response_format is rejected by backend
            assert "response_format" in body
            return httpx.Response(400, json={"error": "response_format unsupported"})
        # Stage 2 fallback omits response_format and returns fenced JSON
        assert "response_format" not in body
        fenced = (
            "```json\n"
            + json.dumps(
                {
                    "terminal_name": "TDD Orison",
                    "terminal_type": "commodity",
                    "environment": "LIVE",
                    "prices": [
                        {
                            "commodity": "Laranite",
                            "price_buy": 25.0,
                            "price_sell": 31.0,
                            "scu_stock": 200,
                            "row_confidence": 0.9,
                        }
                    ],
                }
            )
            + "\n```"
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": fenced}}]})

    async def _go() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            runner = VisionOcrRunner(
                VisionOcrConfig(
                    enabled=True,
                    llm_base_url="http://127.0.0.1:11434/v1",
                    vision_model="mock-vlm",
                ),
                client=client,
            )
            cls_res = await runner.classify(img_path)
            assert cls_res.kind == ScreenshotKind.COMMODITY_TERMINAL
            ext_res = await runner.extract(img_path, cls_res.kind)
            assert isinstance(ext_res, CommodityTerminalExtraction)
            assert ext_res.terminal_name == "TDD Orison"
            assert ext_res.prices[0].commodity == "Laranite"
            assert len(seen_payloads) == 3

    _run(_go())


def test_reupload_rewrites_missing_blob_for_live_job(tmp_path):
    db_file = _make_db(tmp_path)
    uploads = tmp_path / "uploads"
    runner = _make_runner(
        ScreenshotClassification(),
        CommodityTerminalExtraction(terminal_name="T"),
    )

    async def _go():
        worker = OcrIngestWorker(
            db_path=db_file,
            runner=runner,
            dictionaries_provider=CanonicalDictionaries,
        )
        await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=uploads,
        )
        stored = next(uploads.iterdir())
        stored.unlink()
        again = await worker.enqueue_file(
            owner_key="owner-a",
            source_channel="test",
            file_bytes=_PNG_1X1,
            filename="a.png",
            uploads_dir=uploads,
        )
        return again, stored

    again, stored = _run(_go())
    assert again.deduplicated is True
    assert stored.is_file()
    assert stored.read_bytes() == _PNG_1X1


def test_stage2_model_is_sent_and_triage_off_still_classifies(tmp_path: Path) -> None:
    img_path = tmp_path / "shot.png"
    img_path.write_bytes(_PNG_1X1)
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        if len(seen) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '{"kind":"ASOP_HANGAR","environment":"LIVE","confidence":0.9}'
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ships": []}'}}]},
        )

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    runner = VisionOcrRunner(
        VisionOcrConfig(
            llm_base_url="http://127.0.0.1:11434/v1",
            vision_model="stage1-model",
            stage2_model="stage2-model",
            triage_enabled=False,
        ),
        client=client,
    )

    async def _go() -> tuple[ScreenshotClassification, ScreenshotClassification]:
        try:
            classified = await runner.classify(img_path)
            await runner.extract(img_path, ScreenshotKind.ASOP_HANGAR)
            forced = await runner.classify(img_path, forced_label=ScreenshotKind.COMMODITY_TERMINAL)
            return classified, forced
        finally:
            await client.aclose()

    classified, forced = asyncio.run(_go())
    assert classified.kind == ScreenshotKind.ASOP_HANGAR
    assert any(req.get("model") == "stage2-model" for req in seen)
    assert forced.kind == ScreenshotKind.COMMODITY_TERMINAL
    assert forced.confidence == 1.0
