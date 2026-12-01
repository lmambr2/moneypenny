"""Tests for default-deny RightsEvaluator, exact Web<->TS linking, and BrainDisposer."""

from __future__ import annotations

from pathlib import Path

import pytest

from moneypenny.config import RightsSettings, RuntimePaths, Secrets
from moneypenny.control import BrainDisposer, CommandResult, CommandRouter, parse_command
from moneypenny.rights import Identity, RightsEvaluator, Role, link_web_user_to_ts_groups
from moneypenny.runtime import AppRuntime


def test_exact_web_to_ts_nickname_link_rejects_substrings() -> None:
    ts_clients = [
        {"id": 1, "nickname": "ColonelAllie", "server_groups": ["6", "7"]},
        {"id": 2, "nickname": "Allie", "server_groups": ["7"]},
    ]
    assert link_web_user_to_ts_groups("Allie", ts_clients) == ("7",)
    assert link_web_user_to_ts_groups("ColonelAllie", ts_clients) == ("6", "7")
    # Substring or case mismatch must NEVER inherit admin groups!
    assert link_web_user_to_ts_groups("Colonel", ts_clients) == ()
    assert link_web_user_to_ts_groups("colonelallie", ts_clients) == ()
    assert link_web_user_to_ts_groups("", ts_clients) == ()


def test_default_deny_rank_gating() -> None:
    rights = RightsEvaluator(RightsSettings())
    guest = Identity(source="ts_chat", uid="u-guest", name="Visitor")
    display_name_only = Identity(source="ts_chat", uid="u-bad", name="FakeMember", server_groups=("Member",))
    member = Identity(source="ts_chat", uid="u-mem", name="Pilot", server_groups=("7",))
    admin = Identity(source="ts_chat", uid="u-adm", name="Boss", server_groups=("6",))

    assert rights.effective_role(guest) == Role.GUEST
    # Display names must NOT match numeric sgid defaults
    assert rights.effective_role(display_name_only) == Role.GUEST
    assert rights.check_command("play", display_name_only)[0] is False
    assert rights.check_command("ask", display_name_only)[0] is False

    assert rights.check_command("status", guest)[0] is True
    assert rights.check_command("play", guest)[0] is False
    assert rights.check_command("unknown_cmd", member)[0] is False
    assert rights.check_command("ask", member)[0] is True
    assert rights.check_command("play", member)[0] is True
    assert rights.check_command("analyst", member)[0] is False
    assert rights.check_command("kick", member)[0] is False
    assert rights.check_command("kick", admin)[0] is True

    custom_rights = RightsEvaluator(
        RightsSettings(
            admin_server_groups=["106"],
            analyst_server_groups=["105"],
            dj_server_groups=["103"],
            member_server_groups=["102"],
            classification_groups={
                "unclassified": [],
                "org": ["102", "103", "105", "106"],
                "restricted": ["105", "106"],
                "classified": [],
            },
        )
    )
    spec = Identity(source="ts_chat", uid="u-spec", name="Spec", server_groups=("102",))
    assert custom_rights.effective_role(spec) == Role.MEMBER
    assert custom_rights.allowed_classifications(spec) == {"unclassified", "org"}
    # Empty classified list must NOT grant classified access to non-admins
    assert "classified" not in custom_rights.allowed_classifications(guest)
    assert "classified" not in custom_rights.allowed_classifications(spec)


@pytest.mark.asyncio
async def test_brain_disposer_blocks_high_impact_and_enforces_rights() -> None:
    rights = RightsEvaluator(RightsSettings())
    router = CommandRouter(rights)

    async def ok_handler(_cmd, _ident):
        return CommandResult(True, "executed")

    for name in ("skip", "kick", "moveall", "doctrine"):
        router.register(name, ok_handler)

    disposer = BrainDisposer(router)
    admin = Identity(source="ts_chat", uid="a", name="Admin", web_role=Role.ADMIN)
    guest = Identity(source="ts_chat", uid="g", name="Guest", web_role=Role.GUEST)

    # Even for an admin, LLM cannot auto-execute destructive commands like kick/moveall/doctrine reindex
    res_kick = await disposer.dispose_tool_call("kick", "Bob", admin)
    assert res_kick.ok is False
    assert "rejected" in res_kick.reply

    res_reindex = await disposer.dispose_tool_call("doctrine", "reindex", admin)
    assert res_reindex.ok is False
    assert "rejected" in res_reindex.reply

    # Safe tool proposal still passes through caller's rights
    res_guest_skip = await disposer.dispose_tool_call("skip", "", guest)
    assert res_guest_skip.ok is False
    res_admin_skip = await disposer.dispose_tool_call("skip", "", admin)
    assert res_admin_skip.ok is True


@pytest.mark.asyncio
async def test_doctrine_reindex_requires_admin_and_playlist_play_requires_dj(tmp_path: Path) -> None:
    paths = RuntimePaths(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "moneypenny.db",
        music_dir=tmp_path / "music",
        doctrine_dir=tmp_path / "data" / "doctrine",
        exports_dir=tmp_path / "data" / "exports",
        ts_files_dir=None,
        media_socket=tmp_path / "media.sock",
    )
    paths.music_dir.mkdir(parents=True, exist_ok=True)
    runtime = AppRuntime(paths, Secrets.from_env(paths.data_dir))
    try:
        member = Identity(source="web", uid="m1", name="Member", web_role=Role.MEMBER)
        dj = Identity(source="web", uid="d1", name="DJ", web_role=Role.DJ)
        admin = Identity(source="web", uid="a1", name="Admin", web_role=Role.ADMIN)

        res_mem_reindex = await runtime.router.dispatch_text("!doctrine reindex", member)
        assert res_mem_reindex is not None and res_mem_reindex.ok is False
        assert "admin" in res_mem_reindex.reply.lower()

        res_adm_reindex = await runtime.router.dispatch_text("!doctrine reindex", admin)
        assert res_adm_reindex is not None and res_adm_reindex.ok is True

        res_mem_pl = await runtime.router.dispatch_text("!playlist play ops", member)
        assert res_mem_pl is not None and res_mem_pl.ok is False
        assert "dj" in res_mem_pl.reply.lower()

        res_dj_pl = await runtime.router.dispatch_text("!playlist play ops", dj)
        assert res_dj_pl is not None and "Denied" not in res_dj_pl.reply
    finally:
        runtime.db.close()


def test_command_parser_handles_aliases_and_quotes() -> None:
    p = parse_command('!p "Daft Punk" instant crush')
    assert p is not None
    assert p.name == "play"
    assert p.args == ["Daft Punk", "instant", "crush"]
    assert parse_command("hello everyone") is None
