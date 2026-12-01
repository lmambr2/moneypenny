"""Tests for default-deny RightsEvaluator, exact Web<->TS linking, and BrainDisposer."""

from __future__ import annotations

import pytest

from moneypenny.config import RightsSettings
from moneypenny.control import BrainDisposer, CommandResult, CommandRouter, parse_command
from moneypenny.rights import Identity, RightsEvaluator, Role, link_web_user_to_ts_groups


def test_exact_web_to_ts_nickname_link_rejects_substrings() -> None:
    ts_clients = [
        {"id": 1, "nickname": "ColonelAllie", "server_groups": ["Server Admin", "Command"]},
        {"id": 2, "nickname": "Allie", "server_groups": ["Member"]},
    ]
    assert link_web_user_to_ts_groups("Allie", ts_clients) == ("Member",)
    assert link_web_user_to_ts_groups("ColonelAllie", ts_clients) == ("Server Admin", "Command")
    # Substring or case mismatch must NEVER inherit admin groups!
    assert link_web_user_to_ts_groups("Colonel", ts_clients) == ()
    assert link_web_user_to_ts_groups("colonelallie", ts_clients) == ()
    assert link_web_user_to_ts_groups("", ts_clients) == ()


def test_default_deny_rank_gating() -> None:
    rights = RightsEvaluator(RightsSettings())
    guest = Identity(source="ts_chat", uid="u-guest", name="Visitor")
    member = Identity(source="ts_chat", uid="u-mem", name="Pilot", server_groups=("Member",))
    analyst = Identity(source="ts_chat", uid="u-an", name="Intel", server_groups=("Analyst",))
    admin = Identity(source="ts_chat", uid="u-adm", name="Boss", server_groups=("Server Admin",))

    assert rights.check_command("status", guest)[0] is True
    assert rights.check_command("play", guest)[0] is False
    assert rights.check_command("unknown_cmd", member)[0] is False
    assert rights.check_command("ask", member)[0] is True
    assert rights.check_command("analyst", member)[0] is False
    assert rights.check_command("analyst", analyst)[0] is True
    assert rights.check_command("kick", analyst)[0] is False
    assert rights.check_command("kick", admin)[0] is True


@pytest.mark.asyncio
async def test_brain_disposer_blocks_high_impact_and_enforces_rights() -> None:
    rights = RightsEvaluator(RightsSettings())
    router = CommandRouter(rights)

    async def ok_handler(_cmd, _ident):
        return CommandResult(True, "executed")

    for name in ("skip", "kick", "moveall"):
        router.register(name, ok_handler)

    disposer = BrainDisposer(router)
    admin = Identity(source="ts_chat", uid="a", name="Admin", web_role=Role.ADMIN)
    guest = Identity(source="ts_chat", uid="g", name="Guest", web_role=Role.GUEST)

    # Even for an admin, LLM cannot auto-execute destructive commands like kick/moveall
    res_kick = await disposer.dispose_tool_call("kick", "Bob", admin)
    assert res_kick.ok is False
    assert "rejected" in res_kick.reply

    # Safe tool proposal still passes through caller's rights
    res_guest_skip = await disposer.dispose_tool_call("skip", "", guest)
    assert res_guest_skip.ok is False
    res_admin_skip = await disposer.dispose_tool_call("skip", "", admin)
    assert res_admin_skip.ok is True


def test_command_parser_handles_aliases_and_quotes() -> None:
    p = parse_command('!p "Daft Punk" instant crush')
    assert p is not None
    assert p.name == "play"
    assert p.args == ["Daft Punk", "instant", "crush"]
    assert parse_command("hello everyone") is None
