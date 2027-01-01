"""Built-in domain profiles and the active-profile merge."""

from __future__ import annotations

from moneypenny.profiles.base import BaseOCRResult, DomainProfile, MergedProfileContext
from moneypenny.profiles.dev_solo import DEV_SOLO_PROFILE
from moneypenny.profiles.star_citizen import STAR_CITIZEN_PROFILE
from moneypenny.profiles.valheim import VALHEIM_PROFILE

PROFILE_REGISTRY: dict[str, DomainProfile] = {
    STAR_CITIZEN_PROFILE.name: STAR_CITIZEN_PROFILE,
    VALHEIM_PROFILE.name: VALHEIM_PROFILE,
    DEV_SOLO_PROFILE.name: DEV_SOLO_PROFILE,
}


def resolve_active_profiles(names: list[str]) -> MergedProfileContext:
    """Merge named packs. Unknown names and colliding vision routes raise ValueError."""
    selected: list[DomainProfile] = []
    for name in names:
        profile = PROFILE_REGISTRY.get(name)
        if profile is None:
            raise ValueError(f"unknown profile {name!r}")
        selected.append(profile)

    routes: dict[str, type[BaseOCRResult]] = {}
    command_groups: set[str] = set()
    mcp_tool_groups: set[str] = set()
    drop_labels: set[str] = set()
    personas: list[str] = []
    for profile in selected:
        command_groups.update(profile.command_groups)
        mcp_tool_groups.update(profile.mcp_tool_groups)
        drop_labels.update(profile.drop_labels)
        text = profile.persona_prompt.strip()
        if text:
            personas.append(text)
        for key, model in profile.vision_routes.items():
            if key in routes:
                raise ValueError(f"duplicate vision route {key!r}")
            routes[key] = model

    return MergedProfileContext(
        names=tuple(profile.name for profile in selected),
        persona_prompt="\n\n".join(personas),
        command_groups=frozenset(command_groups),
        mcp_tool_groups=frozenset(mcp_tool_groups),
        vision_routes=routes,
        drop_labels=frozenset(drop_labels),
    )


__all__ = [
    "PROFILE_REGISTRY",
    "BaseOCRResult",
    "DomainProfile",
    "MergedProfileContext",
    "resolve_active_profiles",
]
