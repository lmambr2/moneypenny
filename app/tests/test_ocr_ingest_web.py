"""Tests for the OCR ingest web wiring (no network, no real VLM)."""

from __future__ import annotations

import asyncio
import base64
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


def _auth_client(runtime: AppRuntime, client: TestClient, sess: dict[str, Any]) -> TestClient:
    client.cookies.set(SESSION_COOKIE, sess["id"])
    return client


def _all_route_paths(app) -> set:
    from fastapi.routing import _IncludedRouter

    paths = set()

    def walk(routes):
        for r in routes:
            if isinstance(r, _IncludedRouter):
                for ctx in r.effective_candidates():
                    if isinstance(ctx, _IncludedRouter):
                        walk([ctx])
                    else:
                        p = getattr(ctx, "path", None)
                        if p is not None:
                            paths.add(str(p))
            else:
                p = getattr(r, "path", None)
                if p is not None:
                    paths.add(str(p))

    walk(app.routes)
    return paths


def test_both_ingest_routes_mounted(tmp_path: Path) -> None:
    runtime, app, _ = _build(tmp_path)
    paths = _all_route_paths(app)
    assert "/api/v1/ingest/screenshot" in paths
    assert "/api/v1/ingest/review/{ingest_job_id}" in paths


def test_upload_no_session_rejected(tmp_path: Path) -> None:
    _, _, client = _build(tmp_path)
    resp = client.post(
        "/api/v1/ingest/screenshot",
        files={"files": ("x.png", PNG_1X1, "image/png")},
        follow_redirects=False,
    )
    assert resp.status_code != 202
    assert resp.status_code in (307, 401, 403)


def test_upload_member_with_csrf_returns_202_and_calls_enqueue(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    user, sess = _seed_user(runtime, "member", role="member")
    client.cookies.set(SESSION_COOKIE, sess["id"])
    assert runtime.ocr_worker is not None

    calls: list[dict] = []

    async def fake_enqueue_file(**kwargs):
        calls.append(kwargs)
        return IngestUploadResponse(
            ingest_job_id=1,
            batch_id=None,
            screenshot_sha256="deadbeef",
            status=IngestStatus.PENDING,
            deduplicated=False,
        )

    runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[assignment]

    resp = client.post(
        "/api/v1/ingest/screenshot",
        headers={"X-CSRF-Token": sess["csrf_token"]},
        files={"files": ("x.png", PNG_1X1, "image/png")},
    )
    assert resp.status_code == 202, resp.text
    assert len(calls) == 1
    assert calls[0]["owner_key"] == str(user["id"])


def test_upload_member_without_csrf_returns_403(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    _, sess = _seed_user(runtime, "member", role="member")
    client.cookies.set(SESSION_COOKIE, sess["id"])

    async def fake_enqueue_file(**kwargs):
        raise AssertionError("enqueue_file must not be called without CSRF")

    runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[assignment]

    resp = client.post(
        "/api/v1/ingest/screenshot",
        files={"files": ("x.png", PNG_1X1, "image/png")},
    )
    assert resp.status_code == 403


def test_review_member_below_analyst_returns_403(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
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


def test_on_ocr_event_publishes_on_runtime_event_hub(tmp_path: Path) -> None:
    runtime, _, _ = _build(tmp_path)
    q = runtime.events.subscribe()
    asyncio.run(runtime._on_ocr_event("ingest_needs_review", {"ingest_job_id": 1}))
    event_name, payload = q.get_nowait()
    assert event_name == "ocr_ingest:ingest_needs_review"
    assert payload == {"ingest_job_id": 1}
    runtime.events.unsubscribe(q)


def test_review_pending_job_returns_409(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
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


def test_review_bad_payload_returns_400(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    _, sess = _seed_user(runtime, "analyst", role="analyst")
    client.cookies.set(SESSION_COOKIE, sess["id"])
    with runtime.db._lock:
        runtime.db._conn.execute(
            "INSERT INTO ingest_jobs (owner_key, source_channel, file_path, screenshot_sha256, status, detected_kind) "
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


def test_upload_over_16mb_returns_413(tmp_path: Path) -> None:
    runtime, _, client = _build(tmp_path)
    _, sess = _seed_user(runtime, "member", role="member")
    client.cookies.set(SESSION_COOKIE, sess["id"])

    async def fake_enqueue_file(**kwargs):
        raise AssertionError("enqueue_file must not be called for an oversized upload")

    runtime.ocr_worker.enqueue_file = fake_enqueue_file  # type: ignore[assignment]
    resp = client.post(
        "/api/v1/ingest/screenshot",
        headers={"X-CSRF-Token": sess["csrf_token"]},
        files={"files": ("big.png", b"x" * (16 * 1024 * 1024 + 1), "image/png")},
    )
    assert resp.status_code == 413
