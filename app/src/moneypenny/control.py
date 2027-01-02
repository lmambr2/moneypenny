"""Deterministic command parser, router, and LLM tool-proposal disposer.

Core invariant: "Never put the model between a user and skip."
All transport, TS ops, economy, memory, and RAG commands execute deterministically.
When the LLM proposes a tool call, `BrainDisposer` routes it back through the exact
same `RightsEvaluator` + `CommandRouter` before anything executes.
"""

from __future__ import annotations

import shlex
from collections.abc import Awaitable, Callable, Set
from dataclasses import dataclass
from typing import Any

from moneypenny.rights import Identity, RightsEvaluator

ALIASES: dict[str, str] = {
    "p": "play",
    "pn": "playnext",
    "next": "skip",
    "go": "jump",
    "rm": "remove",
    "s": "stop",
    "unpause": "resume",
    "volume": "vol",
    "q": "queue",
    "now": "np",
    "nowplaying": "np",
    "bl": "blacklist",
    "voteskip": "vote",
    "pl": "playlist",
    "fleet": "ships",
    "wo": "workorder",
    "kb": "doctrine",
    "intel": "analyst",
    "reset": "newchat",
    "roastout": "roastoptout",
    "patch": "patchdiff",
    "h": "help",
    "valheim": "valheim-mods",
    "vmods": "valheim-mods",
    "valheimmods": "valheim-mods",
    "ckick": "channelkick",
    "kickchannel": "channelkick",
    "bans": "banlist",
    "sg": "servergroup",
    "group": "servergroup",
    "gm": "broadcast",
    "tsclients": "clients",
    "who": "clients",
    "whois": "clients",
    "tschannels": "channels",
}


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    name: str
    args: list[str]
    raw_args: str


@dataclass(slots=True)
class CommandResult:
    ok: bool
    reply: str
    data: dict[str, Any] | None = None
    speak: bool = False


CommandHandler = Callable[[ParsedCommand, Identity], Awaitable[CommandResult]]
SkillCommandDispatcher = Callable[[ParsedCommand, Identity], Awaitable[CommandResult | None]]


def parse_command(text: str) -> ParsedCommand | None:
    """Parse `!command args...` deterministically. Returns None for plain chat."""
    s = text.strip()
    if not s.startswith("!"):
        return None
    body = s[1:].strip()
    if not body:
        return None
    parts = body.split(None, 1)
    raw_cmd = parts[0].lower()
    cmd = ALIASES.get(raw_cmd, raw_cmd)
    raw_args = parts[1].strip() if len(parts) > 1 else ""
    try:
        args = shlex.split(raw_args) if raw_args else []
    except ValueError:
        args = raw_args.split()
    return ParsedCommand(name=cmd, args=args, raw_args=raw_args)


class CommandRouter:
    def __init__(self, rights: RightsEvaluator) -> None:
        self.rights = rights
        self._handlers: dict[str, CommandHandler] = {}
        self._skill_dispatcher: SkillCommandDispatcher | None = None
        self._profile_gate = None

    def register(self, name: str, handler: CommandHandler) -> None:
        self._handlers[name.lower()] = handler

    def set_skill_dispatcher(self, dispatcher: SkillCommandDispatcher | None) -> None:
        """Register dynamic `!<skill-name>` dispatcher evaluated only after built-in commands."""
        self._skill_dispatcher = dispatcher

    def set_profile_gate(self, gate: Callable[[str], tuple[bool, str]] | None) -> None:
        self._profile_gate = gate

    @property
    def registered_commands(self) -> list[str]:
        return sorted(self._handlers.keys())

    async def dispatch_text(self, text: str, identity: Identity) -> CommandResult | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        return await self.dispatch(parsed, identity)

    async def dispatch(self, cmd: ParsedCommand, identity: Identity) -> CommandResult:
        # Built-in deterministic handlers ALWAYS take precedence over dynamic skills.
        handler = self._handlers.get(cmd.name)
        if handler is not None:
            if self._profile_gate is not None:
                enabled, reason = self._profile_gate(cmd.name)
                if not enabled:
                    return CommandResult(ok=False, reply=reason)
            allowed, reason = self.rights.check_command(cmd.name, identity)
            if not allowed:
                return CommandResult(ok=False, reply=reason)
            return await handler(cmd, identity)

        if self._skill_dispatcher is not None:
            skill_res = await self._skill_dispatcher(cmd, identity)
            if skill_res is not None:
                return skill_res

        allowed, reason = self.rights.check_command(cmd.name, identity)
        if not allowed:
            return CommandResult(ok=False, reply=reason)
        return CommandResult(ok=False, reply=f"Unknown command `!{cmd.name}`. Try `!help`.")


# Safe subset of commands an LLM may propose without elevated TS moderation rights.
LLM_SAFE_COMMANDS: set[str] = {
    "play",
    "playnext",
    "add",
    "skip",
    "stop",
    "pause",
    "resume",
    "seek",
    "vol",
    "queue",
    "np",
    "mode",
    "album",
    "artist",
    "tags",
    "tidal",
    "playlist",
    "radio",
    "follow",
    "status",
    "help",
    "op",
    "workorder",
    "move",
    "poke",
    "clients",
    "channels",
    "remember",
    "recall",
    "forget",
    "kg",
    "mine",
    "refine",
    "craft",
    "trade",
    "ships",
    "crew",
    "patchdiff",
    "doctrine",
    "valheim-mods",
}

# TeamSpeak 6 moderation / admin verbs exposed ONLY to callers cleared by RightsEvaluator.
LLM_TS_ADMIN_COMMANDS: set[str] = {
    "kick",
    "channelkick",
    "ban",
    "unban",
    "banlist",
    "moveclient",
    "moveall",
    "servergroup",
    "broadcast",
}


ECONOMY_COMMANDS = frozenset({"mine", "refine", "craft", "workorder", "trade", "ships", "hangar", "crew", "patchdiff"})
VALHEIM_COMMANDS = frozenset({"valheim-mods", "vmods"})
MUSIC_COMMANDS = frozenset({
    "play", "playnext", "add", "skip", "jump", "prev", "clear", "remove", "mode", "album",
    "artist", "pause", "resume", "seek", "vol", "queue", "np", "playlist", "playlists",
    "rate", "unrate", "vote", "karaoke", "tags", "saveyt", "tidal", "lyrics", "radio",
})

def profile_block_reason(name: str, command_groups: Set[str], *, music_radio_enabled: bool) -> str | None:
    key = name.strip().lower()
    if key in ECONOMY_COMMANDS and "economy" not in command_groups:
        return f"Command `!{key}` is not available for the active profiles."
    if key in VALHEIM_COMMANDS and "valheim" not in command_groups:
        return f"Command `!{key}` is not available for the active profiles."
    if key in MUSIC_COMMANDS and not music_radio_enabled:
        return f"Command `!{key}` is not available for the active profiles."
    return None

# Full set of commands an LLM is permitted to propose (blacklist, voice, doctrine reindex remain blocked).
LLM_PROPOSABLE_COMMANDS: set[str] = LLM_SAFE_COMMANDS | LLM_TS_ADMIN_COMMANDS


class BrainDisposer:
    """Enforces: LLM proposes, deterministic router + rights evaluator disposes."""

    def __init__(
        self,
        router: CommandRouter,
        *,
        allowed_commands: frozenset[str] | None = None,
        max_calls: int = 4,
    ) -> None:
        self.router = router
        self._allowed_commands = allowed_commands
        self.max_calls = max(1, min(8, int(max_calls)))

    @property
    def effective_commands(self) -> frozenset[str]:
        if self._allowed_commands is None:
            return frozenset(LLM_PROPOSABLE_COMMANDS)
        return self._allowed_commands & LLM_PROPOSABLE_COMMANDS

    def commands_for_caller(self, caller: Identity | None = None) -> frozenset[str]:
        """Return commands permitted for `caller` (fail-closed without TS admin verbs if caller is None)."""
        if caller is None:
            return frozenset(self.effective_commands - LLM_TS_ADMIN_COMMANDS)
        return frozenset(
            cmd for cmd in self.effective_commands if self.router.rights.check_command(cmd, caller)[0]
        )

    def scoped(
        self,
        *,
        allowed_commands: frozenset[str] | None,
        max_calls: int = 4,
    ) -> BrainDisposer:
        """Return a turn-scoped disposer intersecting `allowed_commands` with safe proposable commands."""
        return BrainDisposer(self.router, allowed_commands=allowed_commands, max_calls=max_calls)

    def openai_tools(self, caller: Identity | None = None) -> list[dict[str, Any]]:
        """Compact single-tool OpenAI schema minimizing prompt tokens and preserving KV prefix cache."""
        allowed = sorted(self.commands_for_caller(caller))
        if not allowed:
            return []
        has_ts_admin = bool(set(allowed) & LLM_TS_ADMIN_COMMANDS)
        desc = (
            "Execute a deterministic Moneypenny transport, radio, TeamSpeak moderation/admin, "
            "memory, doctrine, or Star Citizen economy command on behalf of the caller when requested."
            if has_ts_admin
            else (
                "Execute a deterministic Moneypenny transport, radio, memory, doctrine, "
                "or Star Citizen economy command on behalf of the caller when requested."
            )
        )
        args_desc = "Arguments for the command (e.g. 'synthwave' or 'quantanium 32 dinyx')."
        if has_ts_admin:
            args_desc += (
                " TS syntax: kick/channelkick '<nick> [reason]'; "
                "ban '<nick|uid> [15m|2h|7d|perm] [reason]'; unban '<ban_id|nick|uid>'; "
                "moveclient '<nick> <channel>'; moveall '<channel>'; "
                "servergroup 'list | add <nick> <group> | remove <nick> <group>'; "
                "broadcast '<msg>'; poke '<nick> <msg>'; move '<channel>'."
            )
        return [
            {
                "type": "function",
                "function": {
                    "name": "execute_bot_command",
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "enum": allowed,
                                "description": "Canonical command verb (without leading !).",
                            },
                            "args": {
                                "type": "string",
                                "description": args_desc,
                            },
                        },
                        "required": ["command"],
                    },
                },
            }
        ]

    async def dispose_tool_call(self, tool_name: str, raw_args: str, identity: Identity) -> CommandResult:
        canonical = ALIASES.get(tool_name.strip().lower(), tool_name.strip().lower())
        if canonical not in LLM_PROPOSABLE_COMMANDS:
            return CommandResult(
                ok=False,
                reply=f"LLM tool proposal rejected: `{canonical}` requires direct operator command.",
            )
        if self._allowed_commands is not None and canonical not in self.effective_commands:
            return CommandResult(
                ok=False,
                reply=f"LLM tool proposal rejected: `{canonical}` is not permitted by active skill.",
            )
        try:
            args = shlex.split(raw_args) if raw_args.strip() else []
        except ValueError:
            args = raw_args.split()
        if canonical == "doctrine" and args and args[0].lower() == "reindex":
            return CommandResult(
                ok=False,
                reply="LLM tool proposal rejected: `doctrine reindex` requires direct operator command.",
            )
        if canonical == "tidal" and args and args[0].lower() in ("login", "logout"):
            return CommandResult(
                ok=False,
                reply="LLM tool proposal rejected: `tidal login/logout` requires direct operator command.",
            )
        parsed = ParsedCommand(name=canonical, args=args, raw_args=raw_args.strip())
        return await self.router.dispatch(parsed, identity)
