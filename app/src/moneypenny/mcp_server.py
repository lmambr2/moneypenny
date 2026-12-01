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
from moneypenny.control import CommandRouter
from moneypenny.rights import Identity, Role

HIGH_IMPACT_TOOLS: set[str] = {"kick", "moveall", "blacklist", "stop"}

MCP_TOOLS: list[Tool] = [
    Tool(
        name="status",
        description="Get Moneypenny media, TeamSpeak, playback, and voice diagnostics.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="play",
        description="Play or queue a local track, YouTube query, or public audio stream.",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    ),
    Tool(
        name="skip",
        description="Skip the current track.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="stop",
        description="Stop playback and clear the music queue (HIGH IMPACT — requires confirmed=true).",
        inputSchema={
            "type": "object",
            "properties": {"confirmed": {"type": "boolean"}},
        },
    ),
    Tool(
        name="doctrine",
        description="Search the rank-gated org doctrine knowledge base.",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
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
        name="ships",
        description="Query the org hangar roster for a member or ship.",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
        },
    ),
    Tool(
        name="kick",
        description="Kick a TeamSpeak client (HIGH IMPACT — requires confirmed=true).",
        inputSchema={
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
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
        method = body.get("method", "")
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

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": [t.model_dump(mode="json") for t in MCP_TOOLS]},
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
    if name == "play":
        return f"!play {args.get('query', '')}".strip()
    if name == "doctrine":
        return f"!doctrine {args.get('query', '')}".strip()
    if name == "refine":
        ore = args.get("ore", "")
        scu = args.get("scu", 1)
        method = args.get("method", "dinyx")
        return f"!refine {ore} {scu} {method}".strip()
    if name == "ships":
        return f"!ships {args.get('query', '')}".strip()
    if name == "kick":
        return f"!kick {args.get('target', '')}".strip()
    return f"!{name}"
