"""Tests for the profile command gate (profile_block_reason, gate, LlmClient, MCP guards)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from moneypenny.brain import LlmClient
from moneypenny.config import AppSettings, LlmSettings, RightsSettings, Secrets
from moneypenny.control import CommandResult, CommandRouter, ParsedCommand, profile_block_reason
from moneypenny.mcp_server import build_mcp_router
from moneypenny.profiles import resolve_active_profiles
from moneypenny.rights import Identity, RightsEvaluator, Role


def _secrets() -> Secrets:
    return Secrets(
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


def _make_router(groups, music_on: bool) -> CommandRouter:
    rights = RightsEvaluator(RightsSettings())
    router = CommandRouter(rights)

    def gate(name: str) -> tuple[bool, str]:
        reason = profile_block_reason(name, groups, music_radio_enabled=music_on)
        return (True, "") if reason is None else (False, reason)

    router.set_profile_gate(gate)
    return router


def _identity() -> Identity:
    return Identity(
        source="ts_chat",
        uid="u-admin",
        name="Admin",
        web_role=Role.ADMIN,
        is_mcp_admin=True,
    )


def test_profile_block_reason_stop_and_play() -> None:
    assert profile_block_reason("stop", set(), music_radio_enabled=False) is None

    reason = profile_block_reason("play", set(), music_radio_enabled=False)
    assert isinstance(reason, str)
    assert reason

    assert profile_block_reason("play", set(), music_radio_enabled=True) is None


def test_resolve_active_profiles_blocks() -> None:
    dev_solo = resolve_active_profiles(["dev_solo"])
    assert profile_block_reason("mine", dev_solo.command_groups, music_radio_enabled=True) is not None
    assert profile_block_reason("valheim-mods", dev_solo.command_groups, music_radio_enabled=True) is not None

    star_citizen = resolve_active_profiles(["star_citizen"])
    assert profile_block_reason("mine", star_citizen.command_groups, music_radio_enabled=True) is None

    valheim = resolve_active_profiles(["valheim"])
    assert profile_block_reason("mine", valheim.command_groups, music_radio_enabled=True) is not None
    assert profile_block_reason("valheim-mods", valheim.command_groups, music_radio_enabled=True) is None


@pytest.mark.asyncio
async def test_command_router_gate_blocks_play_allows_stop() -> None:
    calls = []
    groups = resolve_active_profiles(["dev_solo"]).command_groups
    router = _make_router(groups, music_on=False)

    async def handler(_cmd, _ident):
        calls.append(_cmd.name)
        return CommandResult(ok=True, reply="ran")

    router.register("stop", handler)
    router.register("play", handler)

    stop_res = await router.dispatch(ParsedCommand(name="stop", args=[], raw_args=""), _identity())
    assert stop_res.ok is True
    assert calls == ["stop"]

    play_res = await router.dispatch(ParsedCommand(name="play", args=[], raw_args=""), _identity())
    assert play_res.ok is False
    assert "not available for the active profiles" in play_res.reply
    assert calls == ["stop"]  # handler not called for blocked play


def test_llm_client_profile_persona_appends_and_preserves() -> None:
    settings = LlmSettings()
    original = settings.persona_prompt
    client = LlmClient(settings, _secrets())
    client.profile_persona = "PROFILE-MARKER"

    messages = client._build_messages("hello", session_key="s", context_blocks=None, analyst=False)
    system = messages[0]
    assert system["role"] == "system"
    assert original in system["content"]
    assert "PROFILE-MARKER" in system["content"]
    assert settings.persona_prompt == original

    client.profile_persona = ""
    messages2 = client._build_messages("hello", session_key="s", context_blocks=None, analyst=False)
    assert "PROFILE-MARKER" not in messages2[0]["content"]
    # no blank appended part: content should equal the single persona part
    assert messages2[0]["content"] == original


def test_mcp_tools_list_and_call_profile_gated() -> None:
    settings = AppSettings()
    settings.active_profiles = ["dev_solo"]
    settings.music_radio_enabled = False
    settings.mcp.enabled = True

    secrets = _secrets()
    router = CommandRouter(RightsEvaluator(RightsSettings()))
    mcp_calls: list[str] = []

    async def fake_stop(_c, _i):
        mcp_calls.append("stop")
        return CommandResult(True, "stopped")

    router.register("stop", fake_stop)

    app = FastAPI()
    app.include_router(build_mcp_router(lambda: settings, secrets, router))
    client = TestClient(app)

    hdrs = {"Authorization": "Bearer test-mcp-token"}
    r = client.post("/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "mine" not in names
    assert "play" not in names
    assert "stop" in names

    r2 = client.post(
        "/mcp",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "mine", "arguments": {"ore": "quantanium"}},
        },
    )
    assert r2.status_code == 200
    assert r2.json()["result"]["isError"] is True
