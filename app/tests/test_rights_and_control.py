"""Tests for default-deny RightsEvaluator, exact Web<->TS linking, and BrainDisposer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from moneypenny.config import RightsRule, RightsSettings, RuntimePaths, Secrets
from moneypenny.control import (
    LLM_TS_ADMIN_COMMANDS,
    BrainDisposer,
    CommandResult,
    CommandRouter,
    parse_command,
)
from moneypenny.rights import Identity, RightsEvaluator, Role, link_web_user_to_ts_groups
from moneypenny.runtime import AppRuntime, parse_ban_duration, resolve_ts_client_target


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
    assert rights.check_command("clients", member)[0] is True
    assert rights.check_command("channels", member)[0] is True
    assert rights.check_command("analyst", member)[0] is False
    for cmd in ("kick", "channelkick", "ban", "unban", "banlist", "moveclient", "moveall", "servergroup", "broadcast"):
        assert rights.check_command(cmd, member)[0] is False
        assert rights.check_command(cmd, admin)[0] is True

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

    for name in ("skip", "blacklist", "voice", "doctrine", *sorted(LLM_TS_ADMIN_COMMANDS)):
        router.register(name, ok_handler)

    disposer = BrainDisposer(router)
    admin = Identity(source="ts_chat", uid="a", name="Admin", web_role=Role.ADMIN)
    dj = Identity(source="ts_chat", uid="d", name="DJ", web_role=Role.DJ)
    member = Identity(source="ts_chat", uid="m", name="Member", web_role=Role.MEMBER)
    guest = Identity(source="ts_chat", uid="g", name="Guest", web_role=Role.GUEST)

    # Non-proposable system actions remain blocked even for admin
    for blocked in ("blacklist", "voice"):
        res_blk = await disposer.dispose_tool_call(blocked, "", admin)
        assert res_blk.ok is False
        assert "rejected" in res_blk.reply

    res_reindex = await disposer.dispose_tool_call("doctrine", "reindex", admin)
    assert res_reindex.ok is False
    assert "rejected" in res_reindex.reply

    # TS admin verbs are hidden from guest, member, dj, and caller=None
    for low_caller in (None, guest, member, dj):
        tools = disposer.openai_tools(low_caller)
        enum_vals = set(tools[0]["function"]["parameters"]["properties"]["command"]["enum"]) if tools else set()
        assert enum_vals.isdisjoint(LLM_TS_ADMIN_COMMANDS)

    res_mem_kick = await disposer.dispose_tool_call("kick", "daethman", member)
    assert res_mem_kick.ok is False
    assert "Denied" in res_mem_kick.reply

    # Admin sees all TS admin verbs and executes kick immediately
    admin_enum = set(disposer.openai_tools(admin)[0]["function"]["parameters"]["properties"]["command"]["enum"])
    assert LLM_TS_ADMIN_COMMANDS.issubset(admin_enum)
    res_adm_kick = await disposer.dispose_tool_call("kick", "daethman", admin)
    assert res_adm_kick.ok is True

    # Per-command override grants only overridden verb (`kick`) to SGID 8
    rights.settings = RightsSettings(
        command_overrides={"kick": RightsRule(min_role="admin", allowed_server_groups=["8"])}
    )
    mod = Identity(source="ts_chat", uid="mod1", name="Mod", server_groups=("7", "8"))
    mod_enum = set(disposer.openai_tools(mod)[0]["function"]["parameters"]["properties"]["command"]["enum"])
    assert "kick" in mod_enum
    assert "ban" not in mod_enum
    assert "servergroup" not in mod_enum
    assert (await disposer.dispose_tool_call("kick", "daethman", mod)).ok is True
    assert (await disposer.dispose_tool_call("ban", "daethman", mod)).ok is False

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


@pytest.mark.asyncio
async def test_ts_admin_commands_and_rank_gated_ask_kick(tmp_path: Path) -> None:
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

    # Pure helper assertions
    assert parse_ban_duration("2h") == 7200
    assert parse_ban_duration("15m") == 900
    assert parse_ban_duration("perm") == 0
    assert parse_ban_duration("spamming") is None

    fake_clients = [
        {
            "id": 1,
            "database_id": 1,
            "uid": "BOTUID12345678901234567=",
            "nickname": "Moneypenny",
            "channel_id": 10,
            "client_type": 0,
            "server_groups": ["6"],
        },
        {
            "id": 2,
            "database_id": 2,
            "uid": "admin-uid",
            "nickname": "Graf Cyril Valdar",
            "channel_id": 10,
            "client_type": 0,
            "server_groups": ["6"],
        },
        {
            "id": 3,
            "database_id": 3,
            "uid": "daeth-uid=",
            "nickname": "[1st] Daethman",
            "channel_id": 10,
            "client_type": 0,
            "server_groups": ["7"],
        },
        {
            "id": 4,
            "database_id": 4,
            "uid": "alpha1-uid",
            "nickname": "AlphaOne",
            "channel_id": 10,
            "client_type": 0,
            "server_groups": ["7"],
        },
        {
            "id": 5,
            "database_id": 5,
            "uid": "alpha2-uid",
            "nickname": "AlphaTwo",
            "channel_id": 20,
            "client_type": 0,
            "server_groups": ["7"],
        },
    ]
    fake_channels = [
        {"id": 10, "name": "Ops Room", "parent_id": 0},
        {"id": 20, "name": "Brig", "parent_id": 0},
    ]
    fake_groups = [
        {"id": "6", "name": "Server Admin"},
        {"id": "7", "name": "Member"},
        {"id": "8", "name": "Moderator"},
    ]
    fake_bans = [
        {"ban_id": 42, "last_nickname": "Rowdy", "name": "", "uid": "rowdy-uid=", "duration": 3600, "reason": "spam"},
    ]

    assert resolve_ts_client_target(fake_clients, "Moneypenny", self_client_id=1)[0] is None
    assert "Ambiguous" in resolve_ts_client_target(fake_clients, "Alpha", self_client_id=1)[1]

    calls: list[tuple[str, Any]] = []
    runtime.ipc.connected = True
    runtime.ipc.ts_connected = True
    runtime.ipc.ts_client_id = 1
    runtime.ipc.ts_channel_id = 10

    async def fake_list_clients():
        return fake_clients

    async def fake_list_channels():
        return fake_channels

    async def fake_list_groups():
        return fake_groups

    async def fake_kick_rpc(clid: int, message: str = "", *, from_server: bool = True):
        calls.append(("kick", (clid, message, from_server)))
        return True, "Kicked client."

    async def fake_ban_rpc(*, client_id=None, uid=None, duration_seconds=0, reason=""):
        calls.append(("ban", (client_id, uid, duration_seconds, reason)))
        return True, "Banned target.", 99

    async def fake_list_bans():
        return True, fake_bans, ""

    async def fake_unban_rpc(ban_id: int):
        calls.append(("unban", ban_id))
        return True, "Removed ban."

    async def fake_move_rpc(clid: int, cid: int):
        calls.append(("moveclient", (clid, cid)))
        return True, "Moved client."

    async def fake_join_rpc(*, channel_id=None, channel_name=None):
        calls.append(("join", (channel_id, channel_name)))
        return True, "Joined channel."

    async def fake_send_chat_rpc(body: str, *, target: str = "channel", target_id=None):
        calls.append(("chat", (target, target_id, body)))
        return True, "Sent."

    async def fake_sg_rpc(sgid: int, *, client_db_id: int = 0, client_id=None, add: bool = True):
        calls.append(("servergroup", (sgid, client_db_id, client_id, add)))
        return True, "OK"

    runtime.ipc.list_clients = fake_list_clients  # type: ignore[method-assign]
    runtime.ipc.list_channels = fake_list_channels  # type: ignore[method-assign]
    runtime.ipc.list_server_groups = fake_list_groups  # type: ignore[method-assign]
    runtime.ipc.kick_client_rpc = fake_kick_rpc  # type: ignore[method-assign]
    runtime.ipc.ban_client_rpc = fake_ban_rpc  # type: ignore[method-assign]
    runtime.ipc.list_bans = fake_list_bans  # type: ignore[method-assign]
    runtime.ipc.unban_client_rpc = fake_unban_rpc  # type: ignore[method-assign]
    runtime.ipc.move_client_rpc = fake_move_rpc  # type: ignore[method-assign]
    runtime.ipc.join_channel_rpc = fake_join_rpc  # type: ignore[method-assign]
    runtime.ipc.send_chat_rpc = fake_send_chat_rpc  # type: ignore[method-assign]
    runtime.ipc.modify_server_group_rpc = fake_sg_rpc  # type: ignore[method-assign]

    admin = Identity(source="ts_chat", uid="admin-uid", name="Graf Cyril Valdar", client_id=2, server_groups=("6",))
    member = Identity(source="ts_chat", uid="mem-uid", name="Pilot", client_id=3, server_groups=("7",))

    llm_seen_enums: list[set[str]] = []

    async def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tools = body.get("tools") or []
        if tools:
            llm_seen_enums.append(set(tools[0]["function"]["parameters"]["properties"]["command"]["enum"]))
        # Simulate first round proposing kick, second round confirming
        has_tool_reply = any(m.get("role") == "tool" for m in body["messages"])
        if not has_tool_reply:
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
                                        "id": "call_kick_1",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_bot_command",
                                            "arguments": json.dumps({"command": "kick", "args": "daethman"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        tool_msg = next(m["content"] for m in reversed(body["messages"]) if m.get("role") == "tool")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": tool_msg}}]},
        )

    await runtime.llm._client.aclose()
    runtime.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    try:
        # 1. Admin `!ask kick daethman` -> tool schema exposes `kick`, executes server kick on `[1st] Daethman`
        res_ask_admin = await runtime.router.dispatch_text("!ask kick daethman", admin)
        assert res_ask_admin is not None and res_ask_admin.ok is True
        assert "kick" in llm_seen_enums[-1]
        assert "Kicked [1st] Daethman from server" in res_ask_admin.reply
        assert ("kick", (3, "Kicked by Colonel Moneypenny", True)) in calls

        # 2. Member `!ask kick daethman` -> `kick` omitted from schema AND hallucinated tool call is denied
        calls.clear()
        res_ask_mem = await runtime.router.dispatch_text("!ask kick daethman", member)
        assert res_ask_mem is not None and res_ask_mem.ok is True
        assert "kick" not in llm_seen_enums[-1]
        assert "Denied" in res_ask_mem.reply
        assert calls == []

        # 3. Deterministic TS commands
        assert "[1st] Daethman" in (await runtime.router.dispatch_text("!clients", member)).reply  # type: ignore[union-attr]
        assert "Brig" in (await runtime.router.dispatch_text("!channels", member)).reply  # type: ignore[union-attr]
        assert (await runtime.router.dispatch_text("!channelkick daethman quiet", admin)).ok is True
        assert ("kick", (3, "quiet", False)) in calls

        assert (await runtime.router.dispatch_text("!ban daethman 2h comms spam", admin)).ok is True
        assert ("ban", (3, None, 7200, "comms spam")) in calls
        assert (await runtime.router.dispatch_text("!ban daethman spamming", admin)).ok is True
        assert ("ban", (3, None, 0, "spamming")) in calls
        offline_uid = "ABCDEFGH123456789012="
        assert (await runtime.router.dispatch_text(f"!ban {offline_uid} 1d griefing", admin)).ok is True
        assert ("ban", (None, offline_uid, 86400, "griefing")) in calls
        assert (await runtime.router.dispatch_text("!ban Moneypenny", admin)).ok is False
        res_self_uid = await runtime.router.dispatch_text("!ban BOTUID12345678901234567=", admin)
        assert res_self_uid is not None and res_self_uid.ok is False and "Refusing" in res_self_uid.reply
        res_self_uid_pref = await runtime.router.dispatch_text("!ban uid:BOTUID12345678901234567=", admin)
        assert (
            res_self_uid_pref is not None
            and res_self_uid_pref.ok is False
            and "Refusing" in res_self_uid_pref.reply
        )
        assert (await runtime.router.dispatch_text("!ban Alpha", admin)).ok is False

        assert "#42: Rowdy" in (await runtime.router.dispatch_text("!banlist", admin)).reply  # type: ignore[union-attr]
        assert (await runtime.router.dispatch_text("!unban Rowdy", admin)).ok is True
        assert ("unban", 42) in calls

        assert (await runtime.router.dispatch_text("!moveclient daethman Brig", admin)).ok is True
        assert ("moveclient", (3, 20)) in calls
        assert (await runtime.router.dispatch_text("!moveclient daethman 20", admin)).ok is True
        assert (await runtime.router.dispatch_text("!moveall Brig", admin)).ok is True

        assert "Moderator" in (await runtime.router.dispatch_text("!servergroup list", admin)).reply  # type: ignore[union-attr]
        assert (await runtime.router.dispatch_text("!servergroup add daethman Moderator", admin)).ok is True
        assert ("servergroup", (8, 3, 3, True)) in calls
        assert (await runtime.router.dispatch_text("!servergroup remove daethman Moderator", admin)).ok is True
        assert ("servergroup", (8, 3, 3, False)) in calls

        assert (await runtime.router.dispatch_text("!broadcast Fleet muster", admin)).ok is True
        assert ("chat", ("server", None, "Fleet muster")) in calls
        assert (await runtime.router.dispatch_text("!poke daethman Wake up", admin)).ok is True
        assert ("chat", ("poke", 3, "Wake up")) in calls
        assert (await runtime.router.dispatch_text("!move Brig", admin)).ok is True
        assert ("join", (None, "Brig")) in calls
        assert (await runtime.router.dispatch_text("!follow", admin)).ok is True
    finally:
        await runtime.llm.close()
        runtime.db.close()


def test_command_parser_handles_aliases_and_quotes() -> None:
    p = parse_command('!p "Daft Punk" instant crush')
    assert p is not None
    assert p.name == "play"
    assert p.args == ["Daft Punk", "instant", "crush"]
    assert parse_command("hello everyone") is None
