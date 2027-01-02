"""Opt-in MCP server mounted at `/mcp` (JSON-RPC 2.0) with constant-time Bearer auth
and explicit confirmation policy for high-impact tools.

Uses the official `mcp` package types while routing every action through the single
`CommandRouter` + `RightsEvaluator` seam.
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from mcp.types import Tool

from moneypenny.config import McpSettings, Secrets
from moneypenny.control import CommandRouter, profile_block_reason
from moneypenny.profiles import resolve_active_profiles
from moneypenny.rights import Identity, Role


def _profile_block(settings, name: str) -> str | None:
    ctx = resolve_active_profiles(list(settings.active_profiles))
    return profile_block_reason(
        name,
        ctx.command_groups,
        music_radio_enabled=settings.music_radio_enabled,
    )

HIGH_IMPACT_TOOLS: set[str] = {"kick", "moveall", "blacklist"}

MCP_TOOLS: list[Tool] = [
    Tool(
        name="status",
        description="Get Moneypenny media, TeamSpeak, playback, radio, op, and voice diagnostics.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="play",
        description="Immediately play a local track, YouTube query, or audio stream.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    Tool(
        name="add",
        description="Append a track, YouTube query, or stream to the music queue.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    Tool(
        name="pause",
        description="Pause active music playback.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="resume",
        description="Resume paused music playback.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="skip",
        description="Skip the current track.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="stop",
        description="Stop playback and clear the music queue.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="vol",
        description="Get or set playback volume percentage (0-100).",
        inputSchema={"type": "object", "properties": {"volume": {"type": "number"}}},
    ),
    Tool(
        name="queue",
        description="View the upcoming music queue.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="np",
        description="Show the currently playing track.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="playlist",
        description=(
            "Manage playlists ('list', 'create <name>', 'play <name>', 'add <name> [query]', 'remove <name> <pos>')."
        ),
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="radio",
        description="Control autonomous Radio Director ('on', 'off', 'status').",
        inputSchema={"type": "object", "properties": {"state": {"type": "string"}}},
    ),
    Tool(
        name="ask",
        description="Ask Colonel Moneypenny a question grounded in doctrine, memory, and org KG.",
        inputSchema={"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
    ),
    Tool(
        name="analyst",
        description="Run a 31B Analyst intelligence query grounded in rank-gated doctrine.",
        inputSchema={"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
    ),
    Tool(
        name="doctrine",
        description="Search the rank-gated org doctrine knowledge base.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    Tool(
        name="remember",
        description="Store a persistent fact in caller memory.",
        inputSchema={"type": "object", "properties": {"fact": {"type": "string"}}, "required": ["fact"]},
    ),
    Tool(
        name="recall",
        description="Search caller personal memory.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
    ),
    Tool(
        name="forget",
        description="Delete a personal memory or KG entry ('kg <id|query>' or '<id|query|all>').",
        inputSchema={"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    Tool(
        name="kg",
        description="Query or add org Temporal Knowledge Graph facts ('add <subject> <fact>' or '<search>').",
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="mine",
        description="Look up Star Citizen mining ore baseline values across the 38-ore catalog.",
        inputSchema={"type": "object", "properties": {"ore": {"type": "string"}}},
    ),
    Tool(
        name="refine",
        description="Calculate Star Citizen ore refinery yield, fee, and profit.",
        inputSchema={
            "type": "object",
            "properties": {
                "ore": {"type": "string"},
                "scu": {"type": "number"},
                "method": {"type": "string"},
            },
            "required": ["ore", "scu"],
        },
    ),
    Tool(
        name="workorder",
        description="List or create org crafting/supply work orders ('list' or '<item> <qty>').",
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="trade",
        description="Look up Star Citizen commodity prices from terminal OCR snapshots & UEX.",
        inputSchema={"type": "object", "properties": {"commodity": {"type": "string"}}, "required": ["commodity"]},
    ),
    Tool(
        name="ships",
        description="Query the org hangar roster for a member or ship.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
    ),
    Tool(
        name="crew",
        description="Recommend a wing composition matching online pilots' ships to a mission profile.",
        inputSchema={"type": "object", "properties": {"mission": {"type": "string"}}},
    ),
    Tool(
        name="op",
        description="Manage live Ops Scribe ('start <name>', 'note <text>', 'status', 'end').",
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}, "required": ["args"]},
    ),
    Tool(
        name="roast",
        description="Deliver a quote-backed roast of an org member.",
        inputSchema={"type": "object", "properties": {"target": {"type": "string"}}},
    ),
    Tool(
        name="valheim-mods",
        description="Inspect installed Valheim BepInEx mods, versions, and load logs.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
    ),
    Tool(
        name="skills",
        description="List, inspect, or reload operator skills ('list', 'show <name>', 'reload').",
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="tags",
        description="Show or edit track metadata tags ('show [key]' or 'set [key|current] key=val ...').",
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="tidal",
        description=(
            "Search or play Tidal HiFi lossless tracks or inspect Tidal session status "
            "('status', 'search <query>', 'play <query>')."
        ),
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}},
    ),
    Tool(
        name="whisper",
        description=(
            "Target TeamSpeak voice whisper ('channel <id>', 'client <id|nick>', 'group <id>', 'all', 'clear')."
        ),
        inputSchema={"type": "object", "properties": {"args": {"type": "string"}}, "required": ["args"]},
    ),
    Tool(
        name="broadcast",
        description="Send a server-wide TeamSpeak text broadcast message.",
        inputSchema={"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    ),
    Tool(
        name="patchdiff",
        description="Diff current Star Citizen commodity prices and fleet ship specs against stored baselines.",
        inputSchema={"type": "object", "properties": {"label": {"type": "string"}}},
    ),
    Tool(
        name="blacklist",
        description="Blacklist and skip the active track (HIGH IMPACT — requires confirmed=true).",
        inputSchema={"type": "object", "properties": {"reason": {"type": "string"}, "confirmed": {"type": "boolean"}}},
    ),
    Tool(
        name="moveall",
        description="Move all connected TeamSpeak users to a channel ID (HIGH IMPACT — requires confirmed=true).",
        inputSchema={
            "type": "object",
            "properties": {"channel_id": {"type": "integer"}, "confirmed": {"type": "boolean"}},
            "required": ["channel_id"],
        },
    ),
    Tool(
        name="kick",
        description="Kick a TeamSpeak client (HIGH IMPACT — requires confirmed=true).",
        inputSchema={
            "type": "object",
            "properties": {"target": {"type": "string"}, "confirmed": {"type": "boolean"}},
            "required": ["target"],
        },
    ),
]


def verify_bearer_token(authorization: str | None, expected_token: str) -> bool:
    if not expected_token or not authorization:
        return False
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected_token)


def build_mcp_router(
    get_settings: Any,
    secrets: Secrets,
    command_router: CommandRouter,
) -> APIRouter:
    router = APIRouter(prefix="/mcp", tags=["mcp"])

    def _require_mcp(authorization: str | None) -> None:
        mcp_cfg: McpSettings = get_settings().mcp
        if not mcp_cfg.enabled:
            raise HTTPException(status_code=404, detail="MCP server is disabled")
        if not verify_bearer_token(authorization, secrets.mcp_token):
            raise HTTPException(status_code=401, detail="Invalid or missing MCP Bearer token")

    @router.post("")
    async def mcp_rpc(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_mcp(authorization)
        body = await request.json()
        req_id = body.get("id")
        method = str(body.get("method", ""))
        params = body.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "moneypenny-v2", "version": "2.0.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "ping" or method.startswith("notifications/"):
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            settings = get_settings()
            tools = [
                t
                for t in MCP_TOOLS
                if t.name == "stop" or _profile_block(settings, t.name) is None
            ]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": [t.model_dump(mode="json", by_alias=True) for t in tools]},
            }

        if method == "tools/call":
            name = str(params.get("name") or "").strip().lower()
            args = params.get("arguments") or {}
            mcp_cfg: McpSettings = get_settings().mcp
            if (
                name in HIGH_IMPACT_TOOLS
                and mcp_cfg.require_confirmation_for_high_impact
                and not bool(args.get("confirmed"))
            ):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": f"NEEDS_CONFIRMATION: high-impact tool `{name}` requires confirmed=true.",
                            }
                        ],
                    },
                }

            prof_reason = _profile_block(get_settings(), name)
            if prof_reason:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": prof_reason}],
                    },
                }

            cmd_line = _tool_to_command(name, args)
            identity = Identity(
                source="mcp",
                uid="mcp-agent",
                name="MCP Agent",
                web_role=Role.ADMIN,
                is_mcp_admin=True,
            )
            res = await command_router.dispatch_text(cmd_line, identity)
            if res is None:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": not res.ok,
                    "content": [{"type": "text", "text": res.reply}],
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unknown method: {method}"},
        }

    return router


def _tool_to_command(name: str, args: dict[str, Any]) -> str:
    single_arg_map = {
        "play": "query",
        "add": "query",
        "doctrine": "query",
        "ships": "query",
        "recall": "query",
        "vol": "volume",
        "playlist": "args",
        "kg": "args",
        "workorder": "args",
        "op": "args",
        "radio": "state",
        "ask": "prompt",
        "analyst": "prompt",
        "remember": "fact",
        "forget": "target",
        "mine": "ore",
        "trade": "commodity",
        "crew": "mission",
        "roast": "target",
        "valheim-mods": "query",
        "skills": "args",
        "tags": "args",
        "tidal": "args",
        "whisper": "args",
        "broadcast": "message",
        "patchdiff": "label",
        "blacklist": "reason",
        "moveall": "channel_id",
        "kick": "target",
    }
    if name == "refine":
        ore = args.get("ore", "")
        scu = args.get("scu", 1)
        method = args.get("method", "dinyx")
        return f"!refine {ore} {scu} {method}".strip()
    if name == "kick":
        val = args.get("target") or args.get("nickname") or ""
        return f"!kick {val}".strip()
    if name in single_arg_map:
        val = args.get(single_arg_map[name], "")
        return f"!{name} {val}".strip()
    return f"!{name}"
