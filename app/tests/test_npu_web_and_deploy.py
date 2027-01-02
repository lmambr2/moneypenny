"""Phase 4 tests for Operator Console NPU/profile controls, HTMX badge, and systemd templates."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from moneypenny.config import RuntimePaths, Secrets, validate_active_profiles
from moneypenny.runtime import AppRuntime
from moneypenny.web.app import create_app


def _make_runtime_and_client(tmp_path: Path) -> tuple[AppRuntime, TestClient, str]:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
    )
    secrets = Secrets(
        ts_server_password="ts-pw-secret",
        ts_webquery_api_key="wq-secret",
        ts_identity="",
        llm_api_key="llm-secret-value",
        uex_api_key="",
        tidal_token="",
        spotify_client_id="",
        spotify_client_secret="",
        mcp_token="mcp-secret-value",
        session_secret="session-secret-0123456789abcdef",
    )
    runtime = AppRuntime(paths, secrets)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    r_setup = client.post(
        "/setup",
        data={"username": "admin", "password": "StrongAdminPassword123!"},
        follow_redirects=False,
    )
    assert r_setup.status_code == 303
    r_dash = client.get("/settings")
    assert r_dash.status_code == 200
    # Extract CSRF token from hx-headers JSON attribute on <body>
    marker = '"X-CSRF-Token": "'
    start = r_dash.text.index(marker) + len(marker)
    end = r_dash.text.index('"', start)
    csrf = r_dash.text[start:end]
    return runtime, client, csrf


def test_duplicate_ocr_routes_rejected_by_profile_validator() -> None:
    with pytest.raises(ValueError, match="Duplicate OCR vision route"):
        validate_active_profiles(
            ["alpha", "beta"],
            vision_routes_by_profile={
                "alpha": ("terminal_price", "shared_shot"),
                "beta": ("shared_shot", "other_shot"),
            },
        )


def test_settings_page_npu_controls_save_and_validation_errors(tmp_path: Path) -> None:
    runtime, client, csrf = _make_runtime_and_client(tmp_path)
    try:
        page = client.get("/settings")
        assert page.status_code == 200
        body = page.text
        for needle in (
            'name="runtime_tier"',
            'name="active_profiles"',
            'name="npu_enabled"',
            'name="npu_hub_url"',
            'name="vision_triage_enabled"',
            'name="vision_vlm_model"',
            'name="duplex_audit_tap_enabled"',
            "NPU Disabled",
        ):
            assert needle in body, f"Missing expected control or badge: {needle}"
        # Zero secrets exposed over HTTP
        assert "llm-secret-value" not in body
        assert "mcp-secret-value" not in body
        assert "ts-pw-secret" not in body

        # Save valid Phase 4 settings (multi-select active_profiles)
        r_save = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": csrf},
            data={
                "_checkboxes_present": "1",
                "_profiles_present": "1",
                "runtime_tier": "org_full",
                "active_profiles": ["star_citizen", "valheim"],
                "npu_enabled": "on",
                "npu_hub_url": "http://127.0.0.1:18095",
                "npu_timeout_s": "1.5",
                "vision_triage_enabled": "on",
                "vision_vlm_model": "qwen3-vl-8b",
                "duplex_audit_tap_enabled": "on",
            },
        )
        assert r_save.status_code == 200
        saved = runtime.db.get_settings()
        assert saved.runtime_tier == "org_full"
        assert saved.active_profiles == ["star_citizen", "valheim"]
        assert saved.npu_enabled is True
        assert saved.npu_hub_url == "http://127.0.0.1:18095"
        assert saved.npu_timeout_s == 1.5
        assert saved.vision_triage_enabled is True
        assert saved.vision_vlm_model == "qwen3-vl-8b"
        assert saved.duplex_audit_tap_enabled is True

        # Page now renders polling HTMX badge when npu_enabled=True
        page_npu = client.get("/settings")
        assert 'hx-get="/partials/npu-status"' in page_npu.text
        assert 'hx-trigger="load, every 15s"' in page_npu.text

        # Duplicate/unknown profile rejected with clean escaped flash error
        r_dup = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": csrf},
            data={
                "_profiles_present": "1",
                "active_profiles": ["star_citizen", "star_citizen"],
            },
        )
        assert r_dup.status_code == 400
        assert "flash error" in r_dup.text
        assert "Duplicate active profile" in r_dup.text
        assert runtime.db.get_settings().active_profiles == ["star_citizen", "valheim"]

        # Overlapping vision_routes error rendered cleanly when validator raises ValueError
        r_unknown = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": csrf},
            data={
                "_profiles_present": "1",
                "active_profiles": ["<script>bad</script>"],
            },
        )
        assert r_unknown.status_code == 400
        assert "<script>" not in r_unknown.text
        assert "&lt;script&gt;bad&lt;/script&gt;" in r_unknown.text
    finally:
        runtime.db.close()


def test_npu_status_badge_online_fallback_and_timeout_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, client, csrf = _make_runtime_and_client(tmp_path)
    try:
        # Disabled state
        r_off = client.get("/partials/npu-status")
        assert r_off.status_code == 200
        assert "NPU Disabled" in r_off.text

        # Enable NPU
        assert (
            client.post(
                "/actions/settings/save",
                headers={"X-CSRF-Token": csrf},
                data={
                    "npu_enabled": "on",
                    "npu_hub_url": "http://127.0.0.1:18095",
                    "npu_timeout_s": "0.05",
                },
            ).status_code
            == 200
        )

        orig_async_client = httpx.AsyncClient

        def _patch_transport(handler: Any) -> None:
            def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
                kwargs.pop("transport", None)
                return orig_async_client(
                    *args,
                    transport=httpx.MockTransport(handler),
                    **kwargs,
                )

            monkeypatch.setattr(httpx, "AsyncClient", _factory)

        # Case 1: /metrics returns 200 -> NPU Online
        async def ok_metrics(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/metrics":
                return httpx.Response(200, text="hailo_up 1\n")
            return httpx.Response(404)

        _patch_transport(ok_metrics)
        r_on = client.get("/partials/npu-status")
        assert r_on.status_code == 200
        assert "NPU Online" in r_on.text
        assert "badge ok" in r_on.text
        assert 'hx-get="/partials/npu-status"' in r_on.text

        # Case 2: /metrics returns 404 -> falls back to /health 200
        async def health_fallback(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(404)

        _patch_transport(health_fallback)
        r_fb = client.get("/partials/npu-status")
        assert r_fb.status_code == 200
        assert "NPU Online" in r_fb.text

        # Case 3: /metrics times out -> NPU Offline (Fail-Open)
        async def slow_metrics(_request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(1.0)
            return httpx.Response(200, text="late")

        _patch_transport(slow_metrics)
        r_to = client.get("/partials/npu-status")
        assert r_to.status_code == 200
        assert "NPU Offline (Fail-Open)" in r_to.text
        assert "badge warn" in r_to.text
        assert "llm-secret-value" not in r_to.text
    finally:
        runtime.db.close()


def test_systemd_units_and_deploy_script_flags() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    systemd_dir = repo_root / "deploy" / "systemd"

    app_unit = (systemd_dir / "moneypenny-app.service").read_text(encoding="utf-8")
    hailo_unit = (systemd_dir / "hailo-usb-hub.service").read_text(encoding="utf-8")
    splice_unit = (systemd_dir / "neuralsplice.service").read_text(encoding="utf-8")

    for name, text in (
        ("hailo-usb-hub.service", hailo_unit),
        ("neuralsplice.service", splice_unit),
    ):
        assert "[Unit]" in text, f"{name} missing [Unit]"
        assert "[Service]" in text, f"{name} missing [Service]"
        assert "[Install]" in text, f"{name} missing [Install]"
        assert "Requires=" not in text, f"{name} must never use hard Requires="

    assert "hailo-usb-hub.service" in splice_unit
    assert "Wants=hailo-usb-hub.service" in splice_unit

    assert "After=" in app_unit
    assert "Wants=" in app_unit
    assert "Requires=" not in app_unit
    assert "neuralsplice.service" in app_unit
    assert "hailo-usb-hub.service" in app_unit

    help_out = subprocess.run(
        ["bash", str(repo_root / "deploy" / "deploy-server.sh"), "--help"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "--with-hailo-hub" in help_out
    assert "--with-neuralsplice" in help_out


def test_profile_catalog_is_the_domain_packs() -> None:
    from moneypenny.config import profile_vision_routes

    assert profile_vision_routes() == {
        "star_citizen": ("commodity_terminal", "asop_terminal", "cargo_manifest"),
        "valheim": (),
        "dev_solo": ("terminal_error", "whiteboard", "receipt"),
    }
    assert validate_active_profiles(["star_citizen", "dev_solo"]) == [
        "star_citizen",
        "dev_solo",
    ]
    assert validate_active_profiles(["star_citizen", "valheim"]) == [
        "star_citizen",
        "valheim",
    ]


def test_org_full_save_selects_the_duplex_engine(tmp_path: Path) -> None:
    from moneypenny.voice import DuplexVoiceEngine

    runtime, client, csrf = _make_runtime_and_client(tmp_path)
    try:
        resp = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": csrf},
            data={
                "runtime_tier": "org_full",
                "voice_mode": "cascaded",
            },
        )
        assert resp.status_code == 200
        assert "Settings saved" in resp.text
        assert runtime.settings.runtime_tier == "org_full"
        assert runtime.settings.voice.mode == "duplex"
        assert isinstance(runtime.voice, DuplexVoiceEngine)
        assert runtime.voice.settings.mode == "duplex"
    finally:
        stop = getattr(runtime.voice, "_stop", None)
        if stop is not None:
            stop.set()
        task = getattr(runtime.voice, "_supervisor_task", None)
        if task is not None:
            task.cancel()
        runtime.db.close()


def test_vision_settings_reach_the_running_ocr_worker(tmp_path: Path) -> None:
    runtime, client, csrf = _make_runtime_and_client(tmp_path)
    try:
        resp = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": csrf},
            data={
                "runtime_tier": "hybrid_npu",
                "llm_vision_model": "llava",
                "vision_vlm_model": "qwen3-vl-8b",
                "vision_triage_enabled": "1",
            },
        )
        assert resp.status_code == 200
        assert "Settings saved" in resp.text
        assert runtime.ocr_worker is not None
        cfg = runtime.ocr_worker._runner._cfg
        assert cfg.vision_model == "llava"
        assert cfg.stage2_model == "qwen3-vl-8b"
        assert cfg.triage_enabled is True
    finally:
        runtime.db.close()
