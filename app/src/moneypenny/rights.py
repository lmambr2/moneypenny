"""Default-deny rank gating and exact Web<->TS identity linking.

Security invariants:
1. Default-deny: any unknown command or unranked caller is rejected unless explicitly permitted.
2. Exact Web<->TS nickname matching ONLY — substring matching is forbidden so low-privilege
   web users can never inherit high-privilege TeamSpeak server groups.
3. Doctrine classifications are evaluated into an explicit allow-set passed down to SQLite
   BEFORE BM25/vector scoring.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from moneypenny.config import RightsSettings


class Role(IntEnum):
    GUEST = 0
    MEMBER = 1
    DJ = 2
    ANALYST = 3
    ADMIN = 4

    @classmethod
    def parse(cls, name: str) -> Role:
        mapping = {
            "guest": cls.GUEST,
            "member": cls.MEMBER,
            "dj": cls.DJ,
            "operator": cls.DJ,
            "analyst": cls.ANALYST,
            "admin": cls.ADMIN,
        }
        return mapping.get(name.strip().lower(), cls.GUEST)


@dataclass(frozen=True, slots=True)
class Identity:
    source: str  # "ts_chat" | "ts_voice" | "ts_poke" | "web" | "mcp"
    uid: str
    name: str
    client_id: int = 0
    server_groups: tuple[str, ...] = field(default_factory=tuple)
    web_role: Role = Role.GUEST
    is_mcp_admin: bool = False


# Minimum role required per canonical command name.
DEFAULT_COMMAND_ROLES: dict[str, Role] = {
    # Public / informational
    "help": Role.GUEST,
    "status": Role.GUEST,
    "np": Role.GUEST,
    "queue": Role.GUEST,
    "lyrics": Role.GUEST,
    "playlist": Role.MEMBER,
    "playlists": Role.MEMBER,
    "ships": Role.MEMBER,
    "hangar": Role.MEMBER,
    "mine": Role.MEMBER,
    "refine": Role.MEMBER,
    "craft": Role.MEMBER,
    "trade": Role.MEMBER,
    "workorder": Role.MEMBER,
    "remember": Role.MEMBER,
    "recall": Role.MEMBER,
    "forget": Role.MEMBER,
    "kg": Role.MEMBER,
    "diary": Role.MEMBER,
    "crew": Role.MEMBER,
    "roast": Role.MEMBER,
    "roastoptout": Role.GUEST,
    "roastin": Role.MEMBER,
    "ask": Role.MEMBER,
    "newchat": Role.MEMBER,
    "doctrine": Role.MEMBER,
    "doctrine_search": Role.MEMBER,
    "skills": Role.MEMBER,
    "valheim-mods": Role.MEMBER,
    "clients": Role.MEMBER,
    "channels": Role.MEMBER,
    # Music / DJ transport
    "play": Role.DJ,
    "playnext": Role.DJ,
    "add": Role.DJ,
    "skip": Role.DJ,
    "jump": Role.DJ,
    "prev": Role.DJ,
    "clear": Role.DJ,
    "remove": Role.DJ,
    "mode": Role.DJ,
    "album": Role.DJ,
    "artist": Role.DJ,
    "karaoke": Role.DJ,
    "test": Role.DJ,
    "tags": Role.DJ,
    "saveyt": Role.DJ,
    "stop": Role.DJ,
    "pause": Role.DJ,
    "resume": Role.DJ,
    "seek": Role.DJ,
    "vol": Role.DJ,
    "rate": Role.MEMBER,
    "unrate": Role.MEMBER,
    "vote": Role.MEMBER,
    "radio": Role.DJ,
    "tidal": Role.DJ,
    # Analyst / intel
    "analyst": Role.ANALYST,
    "export": Role.ANALYST,
    "op": Role.ANALYST,
    "whisper": Role.ANALYST,
    "patchdiff": Role.ANALYST,
    # Admin / TS moderation / blacklist
    "blacklist": Role.ADMIN,
    "follow": Role.DJ,
    "move": Role.DJ,
    "poke": Role.DJ,
    "moveclient": Role.ADMIN,
    "moveall": Role.ADMIN,
    "kick": Role.ADMIN,
    "channelkick": Role.ADMIN,
    "ban": Role.ADMIN,
    "unban": Role.ADMIN,
    "banlist": Role.ADMIN,
    "servergroup": Role.ADMIN,
    "broadcast": Role.ADMIN,
    "voice": Role.ADMIN,
}


def link_web_user_to_ts_groups(ts_nickname: str | None, ts_clients: list[dict[str, Any]]) -> tuple[str, ...]:
    """Return TS server groups ONLY on an exact case-sensitive nickname match."""
    if not ts_nickname:
        return ()
    target = ts_nickname.strip()
    if not target:
        return ()
    for client in ts_clients:
        if client.get("nickname") == target:
            groups = client.get("server_groups") or []
            return tuple(str(g) for g in groups)
    return ()


class RightsEvaluator:
    def __init__(self, settings: RightsSettings) -> None:
        self.settings = settings

    def effective_role(self, identity: Identity) -> Role:
        if identity.is_mcp_admin:
            return Role.ADMIN

        role = identity.web_role
        if identity.uid and identity.uid in self.settings.admin_uids:
            return Role.ADMIN

        groups = set(identity.server_groups)
        if groups & set(self.settings.admin_server_groups):
            return Role.ADMIN
        if groups & set(self.settings.analyst_server_groups):
            role = max(role, Role.ANALYST)
        if groups & set(self.settings.dj_server_groups):
            role = max(role, Role.DJ)
        if groups & set(self.settings.member_server_groups):
            role = max(role, Role.MEMBER)
        return role

    def check_command(
        self,
        command: str,
        identity: Identity,
        *,
        default_role: Role | None = None,
    ) -> tuple[bool, str]:
        cmd = command.strip().lower().lstrip("!")
        eff = self.effective_role(identity)

        override = self.settings.command_overrides.get(cmd)
        if override is not None:
            if identity.uid and identity.uid in override.allowed_uids:
                return True, "allowed by uid override"
            if set(identity.server_groups) & set(override.allowed_server_groups):
                return True, "allowed by server group override"
            min_role = Role.parse(override.min_role)
            if eff >= min_role:
                return True, "allowed by role override"
            return False, f"Denied: `!{cmd}` requires role `{override.min_role}`."

        min_role = DEFAULT_COMMAND_ROLES.get(cmd, default_role)
        if min_role is None:
            if self.settings.default_deny:
                return False, f"Denied: unknown command `!{cmd}`."
            return True, "allowed"

        if eff >= min_role:
            return True, "allowed"
        return False, f"Denied: `!{cmd}` requires role `{min_role.name.lower()}`."

    def allowed_classifications(self, identity: Identity) -> set[str]:
        """Compute the exact doctrine classification levels visible to `identity`."""
        eff = self.effective_role(identity)
        if eff >= Role.ADMIN:
            return set(self.settings.classification_groups.keys()) | {
                "unclassified",
                "org",
                "restricted",
                "classified",
            }

        allowed: set[str] = set()
        groups = set(identity.server_groups)
        role_floor = {"org": Role.MEMBER, "restricted": Role.ANALYST, "classified": Role.ADMIN}
        for level, req_groups in self.settings.classification_groups.items():
            lvl = level.lower()
            if lvl == "unclassified" and not req_groups:
                allowed.add(lvl)
                continue
            if req_groups and (groups & set(req_groups)):
                allowed.add(lvl)
                continue
            # Role fallback for web console operators without live TS presence
            if lvl in role_floor and eff >= role_floor[lvl]:
                allowed.add(lvl)
        return allowed
