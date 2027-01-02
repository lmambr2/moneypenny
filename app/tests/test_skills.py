"""Comprehensive unit & integration tests for Operator Skills (`{data_dir}/skills/*.md`)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from moneypenny.config import RightsRule, RightsSettings, RuntimePaths, Secrets
from moneypenny.control import BrainDisposer, CommandResult, CommandRouter
from moneypenny.rights import Identity, RightsEvaluator, Role
from moneypenny.runtime import AppRuntime
from moneypenny.skills import (
    SKILL_MAX_FILE_BYTES,
    SKILL_MAX_FILES,
    SKILL_MAX_TOTAL_BYTES,
    SkillRegistry,
)
from moneypenny.web.app import create_app


def _make_paths(tmp_path: Path, skills_dir: Path | None = None) -> RuntimePaths:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
        skills_dir=skills_dir,
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    paths.doctrine_dir.mkdir(parents=True, exist_ok=True)
    paths.effective_skills_dir.mkdir(parents=True, exist_ok=True)
    return paths


def _make_runtime(tmp_path: Path, skills_dir: Path | None = None) -> AppRuntime:
    paths = _make_paths(tmp_path, skills_dir=skills_dir)
    secrets = Secrets.from_env(paths.data_dir)
    return AppRuntime(paths, secrets)


def test_skill_loader_security_invariants_and_caps(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: escaped\n---\nShould never load.", encoding="utf-8")

    # Valid skills
    (skills_dir / "server-rules.md").write_text(
        "---\n"
        "name: server-rules\n"
        "aliases: [srules]\n"
        "tools: []\n"
        "---\n"
        "List approved org server rules and connection details.\n",
        encoding="utf-8",
    )
    (skills_dir / "hangar-dj.md").write_text(
        "---\n"
        "name: hangar-dj\n"
        "min_role: not_a_real_role\n"
        "tools: [play_music, now_playing, select_tracks, kick, move_all_clients, moveall]\n"
        "maxSteps: 2\n"
        "---\n"
        "Prefer local synthwave tracks.\n",
        encoding="utf-8",
    )

    # Skipped templates / dotfiles
    (skills_dir / "hangar-dj.example.md").write_text("---\nname: example-skip\n---\nIgnore me.", encoding="utf-8")
    (skills_dir / ".hidden.md").write_text("---\nname: hidden\n---\nIgnore hidden.", encoding="utf-8")

    # Shadowing built-in commands & aliases must be rejected
    (skills_dir / "play.md").write_text("---\nname: play\n---\nHijack play.", encoding="utf-8")
    (skills_dir / "skip.md").write_text("---\nname: skip\n---\nHijack skip.", encoding="utf-8")
    (skills_dir / "skills.md").write_text("---\nname: skills\n---\nHijack skills.", encoding="utf-8")
    (skills_dir / "valheim-mods.md").write_text("---\nname: valheim-mods\n---\nHijack valheim-mods.", encoding="utf-8")
    (skills_dir / "alias-vmods.md").write_text("---\nname: vmods\n---\nHijack alias vmods.", encoding="utf-8")
    (skills_dir / "alias-p.md").write_text("---\nname: p\n---\nHijack alias p.", encoding="utf-8")
    (skills_dir / "alias-s.md").write_text("---\nname: s\n---\nHijack alias s.", encoding="utf-8")

    # Symlink escaping skills_dir must be rejected
    os.symlink(outside, skills_dir / "symlink-escape.md")

    # File exceeding SKILL_MAX_FILE_BYTES must be rejected
    (skills_dir / "huge.md").write_text("x" * (SKILL_MAX_FILE_BYTES + 10), encoding="utf-8")

    reg = SkillRegistry(skills_dir)
    report = reg.reload()

    loaded_names = {s.name for s in report.loaded}
    assert loaded_names == {"server-rules", "hangar-dj"}
    assert reg.get("server-rules") is not None
    assert reg.get("srules") is reg.get("server-rules")
    assert reg.get("example-skip") is None
    assert reg.get("hidden") is None
    assert reg.get("escaped") is None
    assert reg.get("play") is None
    assert reg.get("skip") is None
    assert reg.get("skills") is None
    assert reg.get("valheim-mods") is None
    assert reg.get("vmods") is None
    assert reg.get("p") is None
    assert reg.get("s") is None

    # Misspelled min_role fails closed to MEMBER (never GUEST)
    hdj = reg.get("hangar-dj")
    assert hdj is not None
    assert hdj.min_role == Role.MEMBER
    assert hdj.max_steps == 2
    assert hdj.declares_tools is True
    # Legacy names map to v2 verbs; destructive commands are stripped by intersection
    assert hdj.allowed_commands == frozenset({"play", "np", "playlist"})

    srules = reg.get("server-rules")
    assert srules is not None
    assert srules.min_role == Role.MEMBER
    assert srules.declares_tools is True
    assert srules.allowed_commands == frozenset()

    assert any("symlink-escape.md" in d for d in report.dropped)
    assert any("huge.md" in d for d in report.dropped)
    assert any("play.md" in d for d in report.dropped)
    assert any("valheim-mods.md" in d for d in report.dropped)


def test_skill_loader_total_byte_and_file_caps(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    # 5 files of 15 KiB = 75 KiB -> 5th file exceeds 64 KiB total cap
    payload = "---\nmin_role: member\n---\n" + ("a" * (15 * 1024))
    for i in range(5):
        (skills_dir / f"big-{i}.md").write_text(payload, encoding="utf-8")

    reg = SkillRegistry(skills_dir)
    report = reg.reload()
    assert len(report.loaded) == 4
    assert report.total_bytes <= SKILL_MAX_TOTAL_BYTES
    assert len(report.dropped) == 1

    # Verify max file count cap (32)
    cap_dir = tmp_path / "cap_skills"
    cap_dir.mkdir()
    for i in range(SKILL_MAX_FILES + 4):
        (cap_dir / f"s-{i:02d}.md").write_text(f"Body for skill {i}\n", encoding="utf-8")
    cap_reg = SkillRegistry(cap_dir)
    cap_report = cap_reg.reload()
    assert len(cap_report.loaded) == SKILL_MAX_FILES
    assert len(cap_report.dropped) == 4


@pytest.mark.asyncio
async def test_runtime_skill_dispatch_rank_gating_reload_and_ask_context(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    skills_dir = paths.effective_skills_dir
    (skills_dir / "server-rules.md").write_text(
        "---\n"
        "name: server-rules\n"
        "aliases: [srules]\n"
        "tools: []\n"
        "---\n"
        "Approved org policies and voice procedures.\n",
        encoding="utf-8",
    )
    (skills_dir / "intel-brief.md").write_text(
        "---\n"
        "name: intel-brief\n"
        "min_role: analyst\n"
        "analyst: true\n"
        "---\n"
        "Compile restricted strategic intelligence brief.\n",
        encoding="utf-8",
    )
    (skills_dir / "admin-audit.md").write_text(
        "---\n"
        "name: admin-audit\n"
        "min_role: admin\n"
        "---\n"
        "Secret admin audit procedure.\n",
        encoding="utf-8",
    )
    # Even if someone places skip.md on disk, built-in !skip remains authoritative
    (skills_dir / "skip.md").write_text("---\nname: skip\n---\nHijack!\n", encoding="utf-8")

    runtime = AppRuntime(paths, Secrets.from_env(paths.data_dir))
    captured_requests: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            captured_requests.append(body)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Server rules: keep comms clear."}}]},
            )
        return httpx.Response(404)

    runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        guest = Identity(source="ts_chat", uid="u-g", name="Guest", web_role=Role.GUEST)
        member = Identity(source="ts_chat", uid="u-m", name="Member", web_role=Role.MEMBER)
        analyst = Identity(source="ts_chat", uid="u-an", name="Analyst", web_role=Role.ANALYST)
        admin = Identity(source="ts_chat", uid="u-ad", name="Admin", web_role=Role.ADMIN)

        # Guest denied !server-rules (fails closed to member)
        res_guest = await runtime.router.dispatch_text("!server-rules", guest)
        assert res_guest is not None and res_guest.ok is False and "Denied" in res_guest.reply

        # Default-deny preserved for nonexistent command
        res_unknown = await runtime.router.dispatch_text("!nonexistent-skill", admin)
        assert res_unknown is not None and res_unknown.ok is False and "Denied: unknown command" in res_unknown.reply

        # Built-in !skip cannot be shadowed
        res_skip = await runtime.router.dispatch_text("!skip", admin)
        assert res_skip is not None and res_skip.ok is True and "Skipped" in res_skip.reply

        # Member runs !server-rules -> Active Operator Skill injected, zero tools exposed (tools: [])
        res_mem = await runtime.router.dispatch_text("!server-rules latest rules", member)
        assert res_mem is not None and res_mem.ok is True
        assert "Server rules" in res_mem.reply
        req0 = captured_requests[-1]
        assert "[Active Operator Skill: !server-rules]" in req0["messages"][0]["content"]
        assert "tools" not in req0
        assert req0["messages"][-1]["content"] == "latest rules"

        # Alias !srules works and shares skill session memory, which !newchat clears
        res_alias = await runtime.router.dispatch_text("!srules summary", member)
        assert res_alias is not None and res_alias.ok is True
        assert runtime.llm.memory.get("u-m:skill:server-rules")
        res_clear = await runtime.router.dispatch_text("!newchat", member)
        assert res_clear is not None and res_clear.ok is True
        assert runtime.llm.memory.get("u-m:skill:server-rules") == []

        # Analyst-only skill denies member and allows analyst
        res_mem_intel = await runtime.router.dispatch_text("!intel-brief check sector", member)
        assert res_mem_intel is not None and res_mem_intel.ok is False and "analyst" in res_mem_intel.reply.lower()
        res_an_intel = await runtime.router.dispatch_text("!intel-brief check sector", analyst)
        assert res_an_intel is not None and res_an_intel.ok is True

        # Command override allows overriding a skill's min_role (e.g. allow guest for !server-rules)
        runtime.rights.settings = RightsSettings(
            command_overrides={"server-rules": RightsRule(min_role="guest")}
        )
        res_guest_override = await runtime.router.dispatch_text("!server-rules", guest)
        assert res_guest_override is not None and res_guest_override.ok is True

        # General !ask packs ONLY role-cleared skills (member never sees admin-audit)
        await runtime.router.dispatch_text("!ask what are the server rules?", member)
        ask_sys = captured_requests[-1]["messages"][0]["content"]
        assert "## !server-rules" in ask_sys
        assert "## !admin-audit" not in ask_sys

        # !skills list / show / reload gating
        res_list_mem = await runtime.router.dispatch_text("!skills", member)
        assert res_list_mem is not None and "!server-rules" in res_list_mem.reply
        assert "!admin-audit" not in res_list_mem.reply

        res_show_denied = await runtime.router.dispatch_text("!skills show admin-audit", member)
        assert res_show_denied is not None and res_show_denied.ok is False and "Denied" in res_show_denied.reply

        res_reload_denied = await runtime.router.dispatch_text("!skills reload", member)
        assert res_reload_denied is not None and res_reload_denied.ok is False
        assert "admin" in res_reload_denied.reply.lower()

        # Hot-reload newly added skill file without restart
        (skills_dir / "cargo-ops.md").write_text(
            "---\nname: cargo-ops\n---\nTrack cargo manifests.\n",
            encoding="utf-8",
        )
        res_reload_ok = await runtime.router.dispatch_text("!skills reload", admin)
        assert res_reload_ok is not None and res_reload_ok.ok is True and "!cargo-ops" in res_reload_ok.reply
        assert runtime.skills.get("cargo-ops") is not None
    finally:
        await runtime.llm.close()
        runtime.db.close()


@pytest.mark.asyncio
async def test_scoped_skill_disposer_enforces_tool_allowlist_and_max_steps(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    (paths.effective_skills_dir / "dj-deck.md").write_text(
        "---\n"
        "name: dj-deck\n"
        "min_role: dj\n"
        "tools: [play_music, skip, kick]\n"
        "maxSteps: 2\n"
        "---\n"
        "Control playback cleanly.\n",
        encoding="utf-8",
    )
    runtime = AppRuntime(paths, Secrets.from_env(paths.data_dir))

    # Direct BrainDisposer unit checks
    rights = RightsEvaluator(RightsSettings())
    dummy_router = CommandRouter(rights)
    called_verbs: list[str] = []

    async def rec(cmd, _ident):
        called_verbs.append(cmd.name)
        return CommandResult(True, f"ran {cmd.name}")

    for v in ("play", "skip", "vol", "kick"):
        dummy_router.register(v, rec)

    root_disposer = BrainDisposer(dummy_router)
    scoped = root_disposer.scoped(allowed_commands=frozenset({"play", "skip"}), max_calls=2)
    dj = Identity(source="ts_chat", uid="d1", name="DJ", web_role=Role.DJ)

    assert scoped.openai_tools()[0]["function"]["parameters"]["properties"]["command"]["enum"] == ["play", "skip"]
    assert (await scoped.dispose_tool_call("vol", "80", dj)).ok is False
    assert "not permitted by active skill" in (await scoped.dispose_tool_call("vol", "80", dj)).reply
    assert (await scoped.dispose_tool_call("kick", "Bob", dj)).ok is False
    assert (await scoped.dispose_tool_call("skip", "", dj)).ok is True
    assert called_verbs == ["skip"]

    # End-to-end LlmClient multi-step tool loop capped by maxSteps=2
    llm_calls: list[dict[str, Any]] = []
    step_count = 0

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        nonlocal step_count
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        llm_calls.append(body)
        step_count += 1
        if step_count <= 2:
            # Propose 1 skip tool call per turn while tools are available
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"tc_{step_count}",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_bot_command",
                                            "arguments": json.dumps({"command": "skip", "args": ""}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "Skipped twice and settled."}}]})

    runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    try:
        res = await runtime.router.dispatch_text("!dj-deck advance two tracks", dj)
        assert res is not None and res.ok is True
        assert "Skipped twice" in res.reply
        # Turn 1 had tools (play, skip); turn 2 had tools (1 step left); turn 3 had NO tools (maxSteps exhausted)
        assert len(llm_calls) == 3
        assert llm_calls[0]["tools"][0]["function"]["parameters"]["properties"]["command"]["enum"] == ["play", "skip"]
        assert "tools" in llm_calls[1]
        assert "tools" not in llm_calls[2]
    finally:
        await runtime.llm.close()
        runtime.db.close()


def test_spoken_voice_skill_trigger_matching(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    skills_dir = runtime.paths.effective_skills_dir
    (skills_dir / "server-rules.md").write_text(
        "---\nname: server-rules\naliases: [srules]\n---\nRules guide.\n",
        encoding="utf-8",
    )
    runtime.skills.reload()
    try:
        assert runtime.skills.match_voice_utterance("server rules") == "!server-rules"
        assert (
            runtime.skills.match_voice_utterance("server rules channel ip please")
            == "!server-rules channel ip please"
        )
        assert runtime.skills.match_voice_utterance("srules latest") == "!server-rules latest"
        assert runtime.skills.match_voice_utterance("random unrelated chatter") is None
    finally:
        runtime.db.close()


def test_web_console_skills_health_diagnostics_and_reload(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    skills_dir = runtime.paths.effective_skills_dir
    (skills_dir / "server-rules.md").write_text(
        "---\nname: server-rules\n---\nApproved org channel rules.\n",
        encoding="utf-8",
    )
    runtime.skills.reload()
    app = create_app(runtime, manage_lifecycle=False)
    admin_client = TestClient(app)

    try:
        # Setup admin user
        admin_client.post(
            "/setup",
            data={"username": "admin", "password": "StrongPassword123!", "ts_nickname": "Admin"},
            follow_redirects=False,
        )

        # Health includes skills_loaded
        health = admin_client.get("/api/health").json()
        assert health["skills_loaded"] == 1

        # Diagnostics displays Operator Skills card
        diag = admin_client.get("/diagnostics")
        assert diag.status_code == 200
        assert "Operator Skills (1)" in diag.text
        assert "server-rules" in diag.text

        m = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', diag.text)
        assert m is not None
        admin_csrf = m.group(1)

        # Missing CSRF rejected 403
        assert admin_client.post("/actions/skills/reload").status_code == 403

        # Member rejected 403
        runtime.db.create_user("pilot", "PilotPassword123!", role="member")
        member_client = TestClient(app)
        member_client.post(
            "/login",
            data={"username": "pilot", "password": "PilotPassword123!"},
            follow_redirects=False,
        )
        m_diag = member_client.get("/diagnostics")
        m_csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', m_diag.text).group(1)  # type: ignore[union-attr]
        assert member_client.post("/actions/skills/reload", headers={"X-CSRF-Token": m_csrf}).status_code == 403

        # Admin reload with CSRF picks up newly added skill file
        (skills_dir / "mining-ops.md").write_text(
            "---\nname: mining-ops\n---\nQuantanium hauling SOP.\n",
            encoding="utf-8",
        )
        r_reload = admin_client.post("/actions/skills/reload", headers={"X-CSRF-Token": admin_csrf})
        assert r_reload.status_code == 200
        assert "Reloaded 2 operator skill(s)" in r_reload.text
        assert admin_client.get("/api/health").json()["skills_loaded"] == 2
    finally:
        runtime.db.close()


@pytest.mark.asyncio
async def test_admin_skill_retains_ts_admin_tools_and_denies_non_admins(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    (paths.effective_skills_dir / "mod-sweep.md").write_text(
        "---\n"
        "name: mod-sweep\n"
        "min_role: admin\n"
        "tools: [clients, kick, move_client]\n"
        "---\n"
        "Perform TeamSpeak moderation sweep.\n",
        encoding="utf-8",
    )
    runtime = AppRuntime(paths, Secrets.from_env(paths.data_dir))
    skill = runtime.skills.get("mod-sweep")
    assert skill is not None
    assert skill.allowed_commands == frozenset({"clients", "kick", "moveclient"})

    seen_tools: list[set[str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            tools = body.get("tools") or []
            if tools:
                seen_tools.append(set(tools[0]["function"]["parameters"]["properties"]["command"]["enum"]))
            return httpx.Response(200, json={"choices": [{"message": {"content": "Sweep complete."}}]})
        return httpx.Response(404)

    await runtime.llm._client.aclose()
    runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        member = Identity(source="ts_chat", uid="m1", name="Member", web_role=Role.MEMBER)
        dj = Identity(source="ts_chat", uid="d1", name="DJ", web_role=Role.DJ)
        admin = Identity(source="ts_chat", uid="a1", name="Admin", web_role=Role.ADMIN)

        assert (await runtime.router.dispatch_text("!mod-sweep", member)).ok is False  # type: ignore[union-attr]
        assert (await runtime.router.dispatch_text("!mod-sweep", dj)).ok is False  # type: ignore[union-attr]
        res_adm = await runtime.router.dispatch_text("!mod-sweep check lobby", admin)
        assert res_adm is not None and res_adm.ok is True
        assert seen_tools[-1] == {"clients", "kick", "moveclient"}
    finally:
        await runtime.llm.close()
        runtime.db.close()
