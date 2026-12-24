"""Tests for the OCR ingest web wiring (no network, no real VLM)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from moneypenny.config import RuntimePaths, Secrets
from moneypenny.ingest_schemas import IngestStatus, IngestUploadResponse
from moneypenny.runtime import AppRuntime
from moneypenny.web.app import SESSION_COOKIE, create_app

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _make_runtime(tmp_path: Path) -> AppRuntime:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=tmp_path / "ts_drop",
        media_socket=tmp_path / "media.sock",
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    paths.doctrine_dir.mkdir(parents=True, exist_ok=True)
    paths.exports_dir.mkdir(parents=True, exist_ok=True)
    assert paths.ts_files_dir is not None
    paths.ts_files_dir.mkdir(parents=True, exist_ok=True)
    secrets = Secrets(
        ts_server_password="",
        ts_webquery_api_key="",
        ts_identity="",
        llm_api_key="",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="test-mcp-token",
        session_secret="test-session-secret",
    )
    return AppRuntime(paths, secrets)


def _build(tmp_path: Path):
    runtime = _make_runtime(tmp_path)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)
    return runtime, app, client


def _seed_user(runtime: AppRuntime, username: str = "member", role: str = "member"):
    user = runtime.db.create_user(username, "TestPassword123!", role=role)
    sess = runtime.db.create_session(user["id"])
    return user, sess


def _all_route_paths(app) -> set[str]:
    return set(app.openapi()["paths"].keys())


def test_both_ingest_routes_mounted(tmp_path: Path) -> None:
    runtime, app, _ = _build(tmp_path)
    try:
        paths = _all_route_paths(app)
        assert "/api/v1/ingest/screenshot" in paths
        assert "/api/v1/ingest/review/{ingest_job_id}" in paths
        assert "/actions/economy/ingest-screenshots" in paths
        assert "/actions/economy/ingest-review/{ingest_job_id}" in paths
    finally:
        runtime.db.close()


def test_upload_no_session_rejected(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        resp = client.post(
            "/api/v1/ingest/screenshot",
            files={"files": ("x.png", PNG_1X1, "image/png")},
            follow_redirects=False,
        )
        assert resp.status_code != 202
        assert resp.status_code in (307, 401, 403)
    finally:
        runtime.db.close()


def test_upload_member_with_csrf_returns_202_and_normalizes_blank_channel(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        user, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        assert runtime.ocr_worker is not None

        calls: list[dict[str, Any]] = []

        async def fake_enqueue_file(**kwargs):
            calls.append(kwargs)
            return IngestUploadResponse(
                ingest_job_id=1,
                batch_id=kwargs.get("batch_id"),
                screenshot_sha256="deadbeef",
                status=IngestStatus.PENDING,
                deduplicated=False,
            )

        runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[method-assign]

        resp = client.post(
            "/api/v1/ingest/screenshot",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            data={"source_channel": ""},
            files={"files": ("x.png", PNG_1X1, "image/png")},
        )
        assert resp.status_code == 202, resp.text
        assert len(calls) == 1
        assert calls[0]["owner_key"] == str(user["id"])
        assert calls[0]["source_channel"] == "operator_console"
    finally:
        runtime.db.close()


def test_upload_batch_validates_all_files_atomically(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        assert runtime.ocr_worker is not None

        calls: list[dict[str, Any]] = []

        async def fake_enqueue_file(**kwargs):
            calls.append(kwargs)
            raise AssertionError("No file should be enqueued when another file in the batch is invalid")

        runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[method-assign]

        resp = client.post(
            "/api/v1/ingest/screenshot",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            files=[
                ("files", ("good.png", PNG_1X1, "image/png")),
                ("files", ("bad.exe", b"nope", "application/octet-stream")),
            ],
        )
        assert resp.status_code == 400
        assert calls == []
    finally:
        runtime.db.close()


def test_upload_member_without_csrf_returns_403(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        assert runtime.ocr_worker is not None

        async def fake_enqueue_file(**kwargs):
            raise AssertionError("enqueue_file must not be called without CSRF")

        runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[method-assign]

        resp = client.post(
            "/api/v1/ingest/screenshot",
            files={"files": ("x.png", PNG_1X1, "image/png")},
        )
        assert resp.status_code == 403
    finally:
        runtime.db.close()


def test_upload_over_16mb_returns_413(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        assert runtime.ocr_worker is not None

        async def fake_enqueue_file(**kwargs):
            raise AssertionError("enqueue_file must not be called for an oversized upload")

        runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[method-assign]
        resp = client.post(
            "/api/v1/ingest/screenshot",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            files={"files": ("big.png", b"x" * (16 * 1024 * 1024 + 1), "image/png")},
        )
        assert resp.status_code == 413
    finally:
        runtime.db.close()


def test_htmx_ingest_escapes_batch_id_html(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        resp = client.post(
            "/actions/economy/ingest-screenshots",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            data={"batch_id": '<img src=x onerror="alert(1)">', "source_channel": ""},
            files={"files": ("shot.png", PNG_1X1, "image/png")},
        )
        assert resp.status_code == 200
        assert "<img" not in resp.text
        assert "&lt;img" in resp.text
        assert 'class="flash"' in resp.text
    finally:
        runtime.db.close()


def test_review_member_below_analyst_returns_403(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])

        resp = client.post(
            "/api/v1/ingest/review/1",
            headers={
                "X-CSRF-Token": sess["csrf_token"],
                "Content-Type": "application/json",
            },
            json={"action": "reject"},
        )
        assert resp.status_code == 403
    finally:
        runtime.db.close()


def test_review_approve_commits_and_second_approve_returns_409(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        user, sess = _seed_user(runtime, "analyst", role="analyst")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        canonical = json.dumps(
            {
                "terminal_name": "Area18 TDD",
                "terminal_type": "commodity",
                "environment": "LIVE",
                "prices": [{"commodity": "Copper", "price_sell": 1650.0, "row_confidence": 0.9}],
            }
        )
        with runtime.db._lock:
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, "
                "status, detected_kind, canonical_json) "
                "VALUES (?, 'test', 'x.png', 'sha-app', 'NEEDS_REVIEW', 'COMMODITY_TERMINAL', ?)",
                (user["id"], canonical),
            )
            runtime.db._conn.commit()
            job_id = int(runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        resp1 = client.post(
            f"/api/v1/ingest/review/{job_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "approve"},
        )
        assert resp1.status_code == 200, resp1.text
        assert resp1.json()["status"] == "VERIFIED"

        snaps = runtime.db.list_terminal_snapshots("Copper", limit=5)
        assert len(snaps) == 1
        assert snaps[0]["terminal_name"] == "Area18 TDD"
        assert snaps[0]["status"] == "verified"

        resp2 = client.post(
            f"/api/v1/ingest/review/{job_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "approve"},
        )
        assert resp2.status_code == 409
    finally:
        runtime.db.close()


def test_review_reject_and_empty_unknown_payload_400(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        user, sess = _seed_user(runtime, "analyst", role="analyst")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        with runtime.db._lock:
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, status) "
                "VALUES (?, 'test', 'x.png', 'sha-rej', 'NEEDS_REVIEW')",
                (user["id"],),
            )
            reject_id = int(runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, "
                "status, detected_kind, canonical_json) "
                "VALUES (?, 'test', 'y.png', 'sha-unk', 'NEEDS_REVIEW', 'UNKNOWN', NULL)",
                (user["id"],),
            )
            unknown_id = int(runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            runtime.db._conn.commit()

        r_bad = client.post(
            f"/api/v1/ingest/review/{unknown_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "approve", "corrected_kind": "ASOP_HANGAR"},
        )
        assert r_bad.status_code == 400

        r_rej = client.post(
            f"/api/v1/ingest/review/{reject_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "reject"},
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["status"] == "REJECTED"
    finally:
        runtime.db.close()


def test_review_pending_job_returns_409(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "analyst", role="analyst")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        with runtime.db._lock:
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, status) "
                "VALUES ('analyst', 'test', 'x.png', 'abc', 'PENDING')"
            )
            runtime.db._conn.commit()
            job_id = runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        resp = client.post(
            f"/api/v1/ingest/review/{job_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "approve"},
        )
        assert resp.status_code == 409
    finally:
        runtime.db.close()


def test_review_bad_payload_returns_400(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "analyst", role="analyst")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        with runtime.db._lock:
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, "
                "status, detected_kind) "
                "VALUES ('analyst', 'test', 'x.png', 'abc', 'NEEDS_REVIEW', 'COMMODITY_TERMINAL')"
            )
            runtime.db._conn.commit()
            job_id = runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        resp = client.post(
            f"/api/v1/ingest/review/{job_id}",
            headers={"X-CSRF-Token": sess["csrf_token"], "Content-Type": "application/json"},
            json={"action": "approve", "corrected_payload": {"prices": []}},
        )
        assert resp.status_code == 400
    finally:
        runtime.db.close()


def test_on_ocr_event_publishes_on_runtime_event_hub(tmp_path: Path) -> None:
    runtime, _, _ = _build(tmp_path)
    try:
        q = runtime.events.subscribe()
        asyncio.run(runtime._on_ocr_event("ingest_needs_review", {"ingest_job_id": 1}))
        event_name, payload = q.get_nowait()
        assert event_name == "ocr_ingest:ingest_needs_review"
        assert payload == {"ingest_job_id": 1}
        runtime.events.unsubscribe(q)
    finally:
        runtime.db.close()


def test_reload_settings_updates_ocr_worker_config(tmp_path: Path) -> None:
    runtime, _, _ = _build(tmp_path)
    try:
        assert runtime.ocr_worker is not None
        updated = runtime.settings.model_copy(deep=True)
        updated.llm.enabled = False
        updated.llm.vision_url = "http://127.0.0.1:9999"
        updated.llm.vision_model = "custom-vision-v2"
        client = runtime.ocr_worker._runner._client
        runtime.reload_settings(updated)
        cfg = runtime.ocr_worker._runner._cfg
        assert cfg.enabled is False
        assert cfg.llm_base_url == "http://127.0.0.1:9999"
        assert cfg.vision_model == "custom-vision-v2"
        assert runtime.ocr_worker._runner._client is client
    finally:
        runtime.db.close()


def test_htmx_bad_magic_returns_400_and_writes_nothing(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        uploads = runtime.paths.data_dir / "ingest_uploads"
        resp = client.post(
            "/actions/economy/ingest-screenshots",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            files={"files": ("fake.png", b"not-a-real-png-header", "image/png")},
        )
        assert resp.status_code == 400
        assert "not a valid image" in resp.text
        assert not uploads.exists() or list(uploads.iterdir()) == []
    finally:
        runtime.db.close()


def test_htmx_batch_over_64mb_returns_413(tmp_path: Path, monkeypatch) -> None:
    import moneypenny.web.app as web_app

    monkeypatch.setattr(web_app, "MAX_BATCH_BYTES", 8)
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])

        async def fake_enqueue_file(**kwargs):
            raise AssertionError("enqueue_file must not run when the batch is over the cap")

        assert runtime.ocr_worker is not None
        runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[method-assign]
        resp = client.post(
            "/actions/economy/ingest-screenshots",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            files=[
                ("files", ("a.png", PNG_1X1, "image/png")),
                ("files", ("b.png", PNG_1X1, "image/png")),
            ],
        )
        assert resp.status_code == 413
        assert "64 MB" in resp.text
    finally:
        runtime.db.close()


def test_economy_unknown_review_disables_approve_and_targets_row(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    try:
        user, sess = _seed_user(runtime, "analyst", role="analyst")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        with runtime.db._lock:
            runtime.db._conn.execute(
                "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, "
                "status, detected_kind) VALUES (?, 'test', 'x.png', 'sha-page', 'NEEDS_REVIEW', 'UNKNOWN')",
                (user["id"],),
            )
            runtime.db._conn.commit()
            job_id = int(runtime.db._conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        resp = client.get("/economy")
        assert resp.status_code == 200, resp.text
        body = resp.text
        assert f'id="ingest-job-{job_id}"' in body
        assert f'hx-target="#ingest-job-{job_id}"' in body
        assert "hx-on::response-error=" in body
        assert "hx-on::htmx:response-error" not in body
        assert "disabled" in body
        assert "no canonical payload" in body
        assert "analyst" in body
        assert user["id"] in body
    finally:
        runtime.db.close()


def test_htmx_batch_cap_stops_reading_early(tmp_path: Path, monkeypatch) -> None:
    from starlette.datastructures import UploadFile as StarletteUploadFile

    import moneypenny.web.app as web_app

    monkeypatch.setattr(web_app, "MAX_BATCH_BYTES", len(PNG_1X1))
    runtime, _, client = _build(tmp_path)
    try:
        _, sess = _seed_user(runtime, "member", role="member")
        client.cookies.set(SESSION_COOKIE, sess["id"])
        assert runtime.ocr_worker is not None
        seen_filenames: list[str] = []

        orig_read = StarletteUploadFile.read

        async def tracking_read(self, size: int = -1):
            seen_filenames.append(str(self.filename))
            return await orig_read(self, size)

        monkeypatch.setattr(StarletteUploadFile, "read", tracking_read)
        resp = client.post(
            "/actions/economy/ingest-screenshots",
            headers={"X-CSRF-Token": sess["csrf_token"]},
            files=[
                ("files", ("first.png", PNG_1X1, "image/png")),
                ("files", ("second.png", PNG_1X1, "image/png")),
                ("files", ("third.png", PNG_1X1, "image/png")),
            ],
        )
        assert resp.status_code == 413
        assert seen_filenames == ["first.png", "second.png"]
    finally:
        runtime.db.close()


def test_ts_file_drop_enqueues_into_ocr_worker(tmp_path: Path) -> None:
    runtime, _, _ = _build(tmp_path)
    try:
        assert runtime.ocr_worker is not None
        res = asyncio.run(runtime._on_screenshot_drop(PNG_1X1, "image/png", "drop.png"))
        assert res is not None
        assert "ingest_job_id" in res
        jobs = runtime.db.list_ingest_jobs(limit=5)
        assert len(jobs) == 1
        assert jobs[0]["owner_key"] == "ts_drop"
        assert jobs[0]["source_channel"] == "ts_drop:drop.png"
        assert jobs[0]["status"] == "PENDING"
    finally:
        runtime.db.close()
