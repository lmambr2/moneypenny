"""Deterministic command parser, router, and LLM tool-proposal disposer.

Core invariant: "Never put the model between a user and skip."
All transport, TS ops, economy, memory, and RAG commands execute deterministically.
When the LLM proposes a tool call, `BrainDisposer` routes it back through the exact
same `RightsEvaluator` + `CommandRouter` before anything executes.
"""

from __future__ import annotations

import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from moneypenny.rights import Identity, RightsEvaluator

ALIASES: dict[str, str] = {
    "p": "play",
    "next": "skip",
    "s": "stop",
    "unpause": "resume",
    "volume": "vol",
    "q": "queue",
    "nowplaying": "np",
    "bl": "blacklist",
    "pl": "playlist",
    "fleet": "ships",
    "wo": "workorder",
    "kb": "doctrine",
    "intel": "analyst",
    "reset": "newchat",
    "h": "help",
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

    def register(self, name: str, handler: CommandHandler) -> None:
        self._handlers[name.lower()] = handler

    @property
    def registered_commands(self) -> list[str]:
        return sorted(self._handlers.keys())

    async def dispatch_text(self, text: str, identity: Identity) -> CommandResult | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        return await self.dispatch(parsed, identity)

    async def dispatch(self, cmd: ParsedCommand, identity: Identity) -> CommandResult:
        allowed, reason = self.rights.check_command(cmd.name, identity)
        if not allowed:
            return CommandResult(ok=False, reply=reason)
        handler = self._handlers.get(cmd.name)
        if handler is None:
            return CommandResult(ok=False, reply=f"Unknown command `!{cmd.name}`. Try `!help`.")
        return await handler(cmd, identity)


# Safe subset of commands an LLM is permitted to propose via tool calls.
# High-impact admin actions (kick, moveall, blacklist, voice) are never auto-executed by LLM.
LLM_PROPOSABLE_COMMANDS: set[str] = {
    "play",
    "add",
    "skip",
    "stop",
    "pause",
    "resume",
    "vol",
    "queue",
    "np",
    "playlist",
    "radio",
    "follow",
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
    "doctrine",
}


class BrainDisposer:
    """Enforces: LLM proposes, deterministic router + rights evaluator disposes."""

    def __init__(self, router: CommandRouter) -> None:
        self.router = router

    def openai_tools(self) -> list[dict[str, Any]]:
        """Compact single-tool OpenAI schema minimizing prompt tokens and preserving KV prefix cache."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "execute_bot_command",
                    "description": (
                        "Execute a deterministic Moneypenny transport, radio, memory, doctrine, "
                        "or Star Citizen economy command on behalf of the caller when requested."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "enum": sorted(LLM_PROPOSABLE_COMMANDS),
                                "description": "Canonical command verb (without leading !).",
                            },
                            "args": {
                                "type": "string",
                                "description": "Arguments for the command (e.g. 'synthwave' or 'quantanium 32 dinyx').",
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
        try:
            args = shlex.split(raw_args) if raw_args.strip() else []
        except ValueError:
            args = raw_args.split()
        if canonical == "doctrine" and args and args[0].lower() == "reindex":
            return CommandResult(
                ok=False,
                reply="LLM tool proposal rejected: `doctrine reindex` requires direct operator command.",
            )
        parsed = ParsedCommand(name=canonical, args=args, raw_args=raw_args.strip())
        return await self.router.dispatch(parsed, identity)
