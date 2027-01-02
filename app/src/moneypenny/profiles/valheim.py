"""Valheim domain pack: dedicated-server mod inspection."""

from __future__ import annotations

from moneypenny.profiles.base import DomainProfile

VALHEIM_PROFILE = DomainProfile(
    name="valheim",
    persona_prompt=(
        "Domain: Valheim dedicated-server inspection. Report installed BepInEx mods "
        "and load state. Do not change the server."
    ),
    command_groups=frozenset({"valheim"}),
    mcp_tool_groups=frozenset({"valheim"}),
    vision_routes={},
    drop_labels=frozenset({"menu", "loading_screen"}),
)
