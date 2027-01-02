"""Tests for read-only Valheim dedicated server BepInEx inspector and Strata tool integration."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from moneypenny.config import LlmSettings, RuntimePaths, Secrets, ValheimSettings
from moneypenny.rights import Identity, Role
from moneypenny.runtime import AppRuntime
from moneypenny.valheim import (
    _normalize_pe_version,
    extract_bepin_plugins,
    extract_pe_version,
    inspect_plugin_entry,
    parse_bepinex_log,
    scan_valheim_bepinex,
)
from moneypenny.web.app import create_app


def _ser_string_1byte(value: str) -> bytes:
    encoded = value.encode("utf-8")
    assert len(encoded) < 128
    return bytes([len(encoded)]) + encoded


def _ser_string_2byte(value: str) -> bytes:
    encoded = value.encode("utf-8")
    n = len(encoded)
    assert n < 16384
    return bytes([0x80 | (n >> 8), n & 0xFF]) + encoded


def _make_bepin_blob(guid: str, name: str, version: str, *, two_byte: bool = False) -> bytes:
    enc = _ser_string_2byte if two_byte else _ser_string_1byte
    return b"\x01\x00" + enc(guid) + enc(name) + enc(version) + b"\x00\x00"


def _make_pe_version_block(key: str, value: str, *, padding: bytes = b"\x00\x00") -> bytes:
    return (key + "\x00").encode("utf-16-le") + padding + (value + "\x00").encode("utf-16-le")


def _make_runtime(tmp_path: Path, *, server_dir: str = "", strata_url: str = "", strata_model: str = "") -> AppRuntime:
    data = tmp_path / "data"
    music = tmp_path / "music"
    doctrine = data / "doctrine"
    exports = data / "exports"
    skills = data / "skills"
    for folder in (data, music, doctrine, exports, skills):
        folder.mkdir(parents=True, exist_ok=True)
    paths = RuntimePaths(
        data_dir=data,
        db_path=data / "moneypenny.db",
        music_dir=music,
        doctrine_dir=doctrine,
        exports_dir=exports,
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
        skills_dir=skills,
    )
    runtime = AppRuntime(paths, Secrets.from_env(data))
    runtime.settings.llm = LlmSettings(
        enabled=True,
        primary_url="http://127.0.0.1:11434",
        primary_model="qwen3.5:27b",
    )
    runtime.settings.valheim = ValheimSettings(
        server_dir=server_dir,
        strata_url=strata_url,
        strata_model=strata_model,
    )
    runtime.reload_settings(runtime.settings)
    return runtime


def test_extract_bepin_plugins_and_pe_version() -> None:
    unicode_name = "é" * 70  # 70 chars (<=120), 140 UTF-8 bytes -> exercises 2-byte SerString
    blob1 = _make_bepin_blob("com.valheim.epicloot", "Epic Loot", "0.10.5")
    blob2 = _make_bepin_blob("org.beardforce.custom", unicode_name, "2.1.0-rc1", two_byte=True)
    malformed = b"\x01\x00\xff\x04test\x03mod\x051.0.0\x00\x00"
    no_term = (
        b"\x01\x00"
        + _ser_string_1byte("com.bad.mod")
        + _ser_string_1byte("Bad")
        + _ser_string_1byte("1.0.0")
        + b"\x01\x00"
    )

    dll_bytes = b"MZ" + b"\x90" * 32 + blob1 + malformed + blob2 + blob1 + no_term
    extracted = extract_bepin_plugins(dll_bytes)
    assert extracted == [
        ("com.valheim.epicloot", "Epic Loot", "0.10.5"),
        ("org.beardforce.custom", unicode_name, "2.1.0-rc1"),
    ]

    assert _normalize_pe_version("1.4.2.0+abc123") == "1.4.2"
    assert _normalize_pe_version("2.5.1.7") == "2.5.1.7"
    assert _normalize_pe_version("4.0.0.0") == ""
    assert _normalize_pe_version("0.0.0.0") == ""

    assert extract_pe_version(b"..." + _make_pe_version_block("ProductVersion", "1.4.2.0")) == "1.4.2"
    assert (
        extract_pe_version(
            _make_pe_version_block("ProductVersion", "4.0.0.0")
            + _make_pe_version_block("FileVersion", "2.5.1.7", padding=b"\x00\x00\x00\x00")
        )
        == "2.5.1.7"
    )
    assert extract_pe_version(_make_pe_version_block("Assembly Version", "0.0.0.0")) == ""


def test_parse_bepinex_log_latest_boot_and_secret_redaction() -> None:
    log_text = "\n".join(
        [
            "[Message:   BepInEx] BepInEx 5.4.19.0 - valheim_server",
            "[Message:   BepInEx] Chainloader ready",
            "[Message:   BepInEx] Chainloader started",
            "[Info   :   BepInEx] Loading [OldObsoleteMod 0.1.0] (com.old.mod)",
            "[Warning:   BepInEx] Old boot warning should not leak into latest boot",
            "unrelated trailer line",
            "[Message:   BepInEx] BepInEx 5.4.22.0 - valheim_server (10/10/2026)",
            "[Info   :   BepInEx] Running under Unity v2022.3.50",
            "[Message:   BepInEx] Chainloader started",
            "[Message:   BepInEx] Chainloader ready",
            "[Info   :   BepInEx] Loading [Jotunn 2.20.1] (com.jotunn.jotunn)",
            "[Info   :   BepInEx] Loading [Server devcommands 1.81.0] (server_devcommands)",
            "[Warning:   BepInEx] Launch args included -password SuperSecretServerPass! on peer",
            "[Message:   BepInEx] Chainloader startup complete (2 plugins)",
        ]
    )
    parsed = parse_bepinex_log(log_text)
    assert parsed["bepinex_version"] == "5.4.22.0"
    assert parsed["boot_count"] == 2
    assert parsed["startup_complete"] == "2 plugins"
    names = [m["name"] for m in parsed["loaded_mods"]]
    assert names == ["Jotunn", "Server devcommands"]
    assert "OldObsoleteMod" not in names
    assert len(parsed["issues"]) == 1
    assert "SuperSecretServerPass!" not in parsed["issues"][0]
    assert "-password [REDACTED]" in parsed["issues"][0]


def test_scan_and_inspect_plugin_security_and_classification(tmp_path: Path) -> None:
    server_dir = tmp_path / "valheim_ds"
    bepinex = server_dir / "BepInEx"
    plugins = bepinex / "plugins"
    epic_dir = plugins / "RandyKnapp-EpicLoot"
    unloaded_dir = plugins / "UnloadedMod"
    epic_dir.mkdir(parents=True)
    unloaded_dir.mkdir(parents=True)

    outside_secret = tmp_path / "host_secret.dll"
    outside_secret.write_bytes(_make_bepin_blob("com.evil.leak", "HostSecretMod", "9.9.9"))
    os.symlink(outside_secret, plugins / "EscapeSymlink.dll")

    (bepinex / "LogOutput.log").write_text(
        "\n".join(
            [
                "[Message:   BepInEx] BepInEx 5.4.22.0 - valheim_server",
                "[Message:   BepInEx] Chainloader started",
                "[Info   :   BepInEx] Loading [Epic Loot 0.10.5] (randyknapp.mods.epicloot)",
                "[Error  :   BepInEx] Issue in EpicLoot with -password ValheimPass99!",
                "[Message:   BepInEx] Chainloader startup complete (1 plugins)",
            ]
        ),
        encoding="utf-8",
    )

    (epic_dir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "EpicLoot",
                "version_number": "0.10.4",
                "description": "Magic item drops",
                "dependencies": ["ValheimModding-Jotunn-2.20.1"],
            }
        ),
        encoding="utf-8",
    )
    (epic_dir / "EpicLoot.dll").write_bytes(
        _make_bepin_blob("randyknapp.mods.epicloot", "Epic Loot", "0.10.5")
    )
    (epic_dir / "YamlDotNet.dll").write_bytes(_make_pe_version_block("ProductVersion", "13.7.1.0"))
    (unloaded_dir / "UnloadedMod.dll").write_bytes(
        _make_bepin_blob("org.test.unloaded", "Unloaded Mod", "1.2.3")
    )

    scan = scan_valheim_bepinex(server_dir)
    assert scan["bepinex_version"] == "5.4.22.0"
    assert scan["total_mods"] == 2
    assert scan["total_libraries"] == 1
    by_name = {m["name"]: m for m in scan["mods"]}
    assert "HostSecretMod" not in by_name
    assert by_name["Epic Loot"]["version"] == "0.10.5"
    assert by_name["Epic Loot"]["status"] == "loaded"
    assert by_name["Unloaded Mod"]["status"] == "unloaded"
    assert scan["libraries"][0]["name"] == "YamlDotNet"
    assert scan["libraries"][0]["version"] == "13.7.1"

    filtered = scan_valheim_bepinex(server_dir, filter_query="epic")
    assert len(filtered["mods"]) == 1
    assert filtered["mods"][0]["name"] == "Epic Loot"

    detail = inspect_plugin_entry(server_dir, "RandyKnapp-EpicLoot")
    assert detail["manifest"]["dependencies"] == ["ValheimModding-Jotunn-2.20.1"]
    assert len(detail["dlls"]) == 2
    assert any("ValheimPass99!" not in iss and "[REDACTED]" in iss for iss in detail["related_issues"])

    traversal = inspect_plugin_entry(server_dir, "../../etc/passwd")
    assert "error" in traversal
    escape = inspect_plugin_entry(server_dir, "EscapeSymlink.dll")
    assert "error" in escape


@pytest.mark.asyncio
async def test_valheim_command_strata_tool_calling_and_offline_fallback(tmp_path: Path) -> None:
    server_dir = tmp_path / "valheim_ds"
    bepinex = server_dir / "BepInEx"
    mod_dir = bepinex / "plugins" / "ValheimModding-Jotunn"
    mod_dir.mkdir(parents=True)
    (bepinex / "LogOutput.log").write_text(
        "[Message:   BepInEx] BepInEx 5.4.22.0 - valheim_server\n"
        "[Message:   BepInEx] Chainloader started\n"
        "[Info   :   BepInEx] Loading [Jotunn 2.20.1] (com.jotunn.jotunn)\n"
        "[Message:   BepInEx] Chainloader startup complete (1 plugins)\n",
        encoding="utf-8",
    )
    (mod_dir / "Jotunn.dll").write_bytes(_make_bepin_blob("com.jotunn.jotunn", "Jotunn", "2.20.1"))

    runtime = _make_runtime(
        tmp_path,
        server_dir=str(server_dir),
        strata_url="http://127.0.0.1:8082",
        strata_model="qwen3.5-9b",
    )
    runtime.reload_settings(runtime.settings.model_copy(update={"active_profiles": ["star_citizen", "valheim"]}))

    seen_bodies: list[dict[str, object]] = []
    call_phase = {"n": 0}

    async def strata_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            call_phase["n"] += 1
            if call_phase["n"] == 1:
                assert body.get("tool_choice") == "required"
                assert body.get("model") == "qwen3.5-9b"
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "inspect_valheim_dedicated_server",
                                                "arguments": json.dumps({"filter": ""}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "BepInEx 5.4.22.0 (1 mod)\nJotunn - 2.20.1",
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404)

    runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(strata_handler))
    try:
        guest = Identity(source="ts_chat", uid="u-g", name="Guest", web_role=Role.GUEST)
        member = Identity(source="ts_chat", uid="u-m", name="Member", web_role=Role.MEMBER)

        denied = await runtime.router.dispatch_text("!valheim-mods", guest)
        assert denied is not None and denied.ok is False and "Denied" in denied.reply

        res = await runtime.router.dispatch_text("!valheim-mods", member)
        assert res is not None and res.ok is True
        assert "BepInEx 5.4.22.0" in res.reply
        assert "Jotunn - 2.20.1" in res.reply
        # Tool result fed back on round 2 must include exact version from disk
        tool_msgs = [m for m in seen_bodies[1]["messages"] if m.get("role") == "tool"]  # type: ignore[index]
        assert len(tool_msgs) == 1
        assert "2.20.1" in str(tool_msgs[0]["content"])

        # Aliases (!vmods / !valheim) resolve to !valheim-mods
        call_phase["n"] = 0
        res_alias = await runtime.router.dispatch_text("!vmods Jotunn", member)
        assert res_alias is not None and res_alias.ok is True and "Jotunn" in res_alias.reply

        # Strata & LLM offline -> deterministic fallback without markdown tables
        async def failing_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        await runtime.llm._client.aclose()
        runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
        fallback = await runtime.router.dispatch_text("!valheim", member)
        assert fallback is not None and fallback.ok is True
        assert "BepInEx 5.4.22.0" in fallback.reply
        assert "Jotunn - 2.20.1" in fallback.reply
        assert "|" not in fallback.reply
    finally:
        await runtime.llm.close()
        runtime.db.close()


def test_valheim_settings_web_console_persistence(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)
    try:
        client.post(
            "/setup",
            data={"username": "admin", "password": "StrongPassword123!", "ts_nickname": "Admin"},
            follow_redirects=False,
        )
        page = client.get("/settings")
        assert page.status_code == 200
        m = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', page.text)
        assert m is not None

        res = client.post(
            "/actions/settings/save",
            headers={"X-CSRF-Token": m.group(1)},
            data={
                "valheim_server_dir": "/srv/valheim-ds",
                "valheim_strata_url": "http://127.0.0.1:8082",
                "valheim_strata_model": "qwen3.5-9b",
            },
        )
        assert res.status_code == 200
        assert runtime.settings.valheim.server_dir == "/srv/valheim-ds"
        assert runtime.settings.valheim.strata_url == "http://127.0.0.1:8082"
        assert runtime.settings.valheim.strata_model == "qwen3.5-9b"
        assert runtime.valheim.settings.server_dir == "/srv/valheim-ds"
    finally:
        runtime.db.close()
