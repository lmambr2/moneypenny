"""Operator Skills loader & registry (`{data_dir}/skills/*.md`).

Brings v1 static operator skills into v2 as first-class rank-gated `!<skill-name>` commands
(e.g., `!valheim-mods`, `!hangar-dj`) plus role-filtered prompt context and live `!skills reload`.

Security & determinism invariants:
- Canonical path containment: rejects symlinks escaping `skills_dir`, dotfiles, and subdirectories.
- Hard resource caps: max 32 skill files, 16 KiB per file, 64 KiB total packed size.
- Built-in command protection: skills can NEVER shadow deterministic built-in commands or aliases
  (`"never put the model between a user and skip"`).
- Default-deny role floor: skills default to `Role.MEMBER` unless `min_role` explicitly specifies
  `guest`, `member`, `dj`, `analyst`, or `admin` (unknown role typos fail closed to `Role.MEMBER`,
  never `Role.GUEST`).
- Tool intersection: any frontmatter `tools:` list is mapped from v1/v2 names and intersected with
  `LLM_PROPOSABLE_COMMANDS`, so skills can never auto-execute destructive admin actions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from moneypenny.control import ALIASES, LLM_PROPOSABLE_COMMANDS, LLM_SAFE_COMMANDS
from moneypenny.rights import DEFAULT_COMMAND_ROLES, Role
from moneypenny.voice import normalize_transcript

SKILL_MAX_FILES = 32
SKILL_MAX_FILE_BYTES = 16 * 1024
SKILL_MAX_TOTAL_BYTES = 64 * 1024

_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)

# Maps legacy v1 skill frontmatter tool identifiers (e.g. `docs/examples/skills/hangar-dj.example.md`)
# onto canonical v2 command verbs before intersecting with the role-capped tool pool.
LEGACY_SKILL_TOOL_MAP: dict[str, tuple[str, ...]] = {
    "play_music": ("play",),
    "add_to_queue": ("add",),
    "queue": ("queue", "add"),
    "select_tracks": ("playlist",),
    "selecttracks": ("playlist",),
    "set_volume": ("vol",),
    "now_playing": ("np",),
    "now": ("np",),
    "list_library_docs": ("doctrine",),
    "read_library_doc": ("doctrine",),
    "search_doctrine": ("doctrine", "doctrine_search"),
    "move_client": ("moveclient",),
    "move_all_clients": ("moveall",),
}

_EXPLICIT_ROLES: dict[str, Role] = {
    "guest": Role.GUEST,
    "member": Role.MEMBER,
    "dj": Role.DJ,
    "operator": Role.DJ,
    "analyst": Role.ANALYST,
    "admin": Role.ADMIN,
}


@dataclass(frozen=True, slots=True)
class OperatorSkill:
    name: str
    filename: str
    description: str
    body: str
    min_role: Role
    declares_tools: bool
    allowed_commands: frozenset[str] | None
    raw_tools: tuple[str, ...]
    max_steps: int
    aliases: tuple[str, ...]
    analyst: bool
    size_bytes: int


@dataclass(frozen=True, slots=True)
class SkillLoadReport:
    loaded: tuple[OperatorSkill, ...]
    dropped: tuple[str, ...]
    total_bytes: int


def _parse_skill_role(raw_role: Any) -> Role:
    """Parse `min_role` safely; missing or misspelled values fail closed to `Role.MEMBER`."""
    if raw_role is None:
        return Role.MEMBER
    key = str(raw_role).strip().lower()
    if not key:
        return Role.MEMBER
    return _EXPLICIT_ROLES.get(key, Role.MEMBER)


def _parse_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip().strip("\"'") for x in raw if str(x).strip().strip("\"'")]
    if isinstance(raw, str):
        inner = raw.strip().lstrip("[").rstrip("]")
        if not inner:
            return []
        return [part.strip().strip("\"'") for part in inner.split(",") if part.strip().strip("\"'")]
    return []


def normalize_skill_tools(raw_tools: list[str], *, min_role: Role = Role.MEMBER) -> frozenset[str]:
    """Translate v1/v2 frontmatter tool names and intersect with the role-capped tool pool."""
    mapped: set[str] = set()
    for item in raw_tools:
        key = item.strip().lower().lstrip("!")
        if not key:
            continue
        if key in LEGACY_SKILL_TOOL_MAP:
            mapped.update(LEGACY_SKILL_TOOL_MAP[key])
            continue
        canonical = ALIASES.get(key, key)
        mapped.add(canonical)
    cap = LLM_PROPOSABLE_COMMANDS if min_role >= Role.ADMIN else LLM_SAFE_COMMANDS
    return frozenset(mapped & cap)


def _parse_skill_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    text = raw.lstrip("\ufeff")
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text.strip()
    fm_block = m.group(1)
    body = m.group(2).strip()
    try:
        loaded = yaml.safe_load(fm_block)
    except yaml.YAMLError:
        loaded = None
    if isinstance(loaded, dict):
        return loaded, body
    # Line-by-line fallback matching v1 `skills.rs` parser for simple `key: value` frontmatter
    fallback: dict[str, Any] = {}
    for line in fm_block.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip():
            fallback[k.strip()] = v.strip()
    return fallback, body


def _derive_description(meta: dict[str, Any], body: str) -> str:
    explicit = str(meta.get("description") or "").strip()
    if explicit:
        return explicit[:140]
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        return s[:140]
    return "Operator skill"


class SkillRegistry:
    """Loads, validates, and indexes `{data_dir}/skills/*.md` operator skills."""

    def __init__(self, skills_dir: Path, *, reserved_commands: set[str] | None = None) -> None:
        self.skills_dir = skills_dir
        base_reserved = set(DEFAULT_COMMAND_ROLES.keys()) | set(ALIASES.keys())
        if reserved_commands:
            base_reserved |= {c.strip().lower().lstrip("!") for c in reserved_commands}
        self._reserved = frozenset(base_reserved)
        self._skills: list[OperatorSkill] = []
        self._by_trigger: dict[str, OperatorSkill] = {}
        self._dropped: list[str] = []
        self._total_bytes: int = 0

    def update_reserved_commands(self, commands: set[str]) -> None:
        self._reserved = frozenset(
            set(DEFAULT_COMMAND_ROLES.keys())
            | set(ALIASES.keys())
            | {c.strip().lower().lstrip("!") for c in commands}
        )

    def reload(self) -> SkillLoadReport:
        """Deterministically scan `skills_dir` and rebuild the live skill index."""
        self._skills.clear()
        self._by_trigger.clear()
        self._dropped.clear()
        self._total_bytes = 0

        if not self.skills_dir.exists() or not self.skills_dir.is_dir():
            return SkillLoadReport(loaded=(), dropped=(), total_bytes=0)

        root = self.skills_dir.resolve()
        try:
            entries = sorted(p.name for p in self.skills_dir.iterdir())
        except OSError:
            return SkillLoadReport(loaded=(), dropped=(), total_bytes=0)

        for fname in entries:
            if fname.startswith(".") or not fname.lower().endswith(".md") or fname.lower().endswith(".example.md"):
                continue
            if len(self._skills) >= SKILL_MAX_FILES:
                self._dropped.append(f"{fname} (max {SKILL_MAX_FILES} files)")
                continue

            raw_path = self.skills_dir / fname
            try:
                resolved = raw_path.resolve()
            except OSError:
                self._dropped.append(f"{fname} (unresolvable)")
                continue

            # Canonical path containment: file must live directly inside `skills_dir`
            if not resolved.is_file() or resolved.parent != root:
                self._dropped.append(f"{fname} (outside skills_dir)")
                continue

            try:
                raw_bytes = resolved.read_bytes()
            except OSError:
                self._dropped.append(f"{fname} (read error)")
                continue

            size = len(raw_bytes)
            if size > SKILL_MAX_FILE_BYTES:
                self._dropped.append(f"{fname} (exceeds {SKILL_MAX_FILE_BYTES} B)")
                continue
            if self._total_bytes + size > SKILL_MAX_TOTAL_BYTES:
                self._dropped.append(f"{fname} (exceeds {SKILL_MAX_TOTAL_BYTES} B total)")
                continue

            text = raw_bytes.decode("utf-8", errors="replace")
            meta, body = _parse_skill_frontmatter(text)
            if not body:
                self._dropped.append(f"{fname} (empty body)")
                continue

            stem = fname[:-3] if fname.lower().endswith(".md") else fname
            raw_name = str(meta.get("name") or stem).strip().lower().lstrip("!")
            if not _SKILL_SLUG_RE.match(raw_name):
                self._dropped.append(f"{fname} (invalid name '{raw_name}')")
                continue
            if raw_name in self._reserved:
                self._dropped.append(f"{fname} (shadows built-in !{raw_name})")
                continue
            if raw_name in self._by_trigger:
                self._dropped.append(f"{fname} (duplicate !{raw_name})")
                continue

            min_role = _parse_skill_role(meta.get("min_role", meta.get("role")))
            declares_tools = "tools" in meta
            raw_tools = tuple(_parse_str_list(meta.get("tools"))) if declares_tools else ()
            allowed_cmds = (
                normalize_skill_tools(list(raw_tools), min_role=min_role) if declares_tools else None
            )

            raw_steps = meta.get("maxSteps", meta.get("max_steps", 3))
            try:
                parsed_steps = int(raw_steps)
            except (TypeError, ValueError):
                parsed_steps = 3
            max_steps = max(1, min(8, parsed_steps if parsed_steps > 0 else 3))

            analyst = str(meta.get("analyst", "")).strip().lower() in ("true", "1", "yes")

            valid_aliases: list[str] = []
            for al in _parse_str_list(meta.get("aliases")):
                slug = al.strip().lower().lstrip("!")
                if (
                    _SKILL_SLUG_RE.match(slug)
                    and slug != raw_name
                    and slug not in self._reserved
                    and slug not in self._by_trigger
                    and slug not in valid_aliases
                ):
                    valid_aliases.append(slug)

            skill = OperatorSkill(
                name=raw_name,
                filename=fname,
                description=_derive_description(meta, body),
                body=body,
                min_role=min_role,
                declares_tools=declares_tools,
                allowed_commands=allowed_cmds,
                raw_tools=raw_tools,
                max_steps=max_steps,
                aliases=tuple(valid_aliases),
                analyst=analyst,
                size_bytes=size,
            )
            self._skills.append(skill)
            self._by_trigger[skill.name] = skill
            for al in skill.aliases:
                self._by_trigger[al] = skill
            self._total_bytes += size

        return SkillLoadReport(
            loaded=tuple(self._skills),
            dropped=tuple(self._dropped),
            total_bytes=self._total_bytes,
        )

    @property
    def count(self) -> int:
        return len(self._skills)

    def get(self, trigger: str) -> OperatorSkill | None:
        key = trigger.strip().lower().lstrip("!")
        return self._by_trigger.get(key)

    def list_all(self) -> list[OperatorSkill]:
        return list(self._skills)

    def list_for_role(self, caller_role: Role) -> list[OperatorSkill]:
        return [s for s in self._skills if caller_role >= s.min_role]

    def packed_prompt_block(self, caller_role: Role) -> str:
        """Pack role-cleared static skills into a single system context block for general `!ask` turns."""
        visible = self.list_for_role(caller_role)
        if not visible:
            return ""
        sections = [f"## !{s.name}\n{s.body}" for s in visible]
        return "Operator skills:\n\n" + "\n\n".join(sections)

    def match_voice_utterance(self, payload: str) -> str | None:
        """Map spoken post-wake utterance (e.g. 'valheim mods ...') to `!<skill-name> [args]`."""
        norm = normalize_transcript(payload)
        if not norm:
            return None
        # Match longest spoken trigger first so specific skill names win over prefixes
        candidates: list[tuple[str, str]] = []
        for skill in self._skills:
            for trig in (skill.name, *skill.aliases):
                phrase = normalize_transcript(trig.replace("-", " ").replace("_", " "))
                if phrase:
                    candidates.append((phrase, skill.name))
        candidates.sort(key=lambda item: len(item[0]), reverse=True)

        for phrase, canonical_name in candidates:
            if norm == phrase and len(phrase.split()) >= 2:
                return f"!{canonical_name}"
            if norm.startswith(f"{phrase} "):
                rest = norm[len(phrase) :].strip()
                if rest:
                    return f"!{canonical_name} {rest}"
        return None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "skills_dir": str(self.skills_dir),
            "loaded_count": len(self._skills),
            "total_bytes": self._total_bytes,
            "max_files": SKILL_MAX_FILES,
            "max_total_bytes": SKILL_MAX_TOTAL_BYTES,
            "skills": [
                {
                    "name": s.name,
                    "aliases": list(s.aliases),
                    "file": s.filename,
                    "min_role": s.min_role.name.lower(),
                    "tools": sorted(s.allowed_commands) if s.allowed_commands is not None else "all_safe",
                    "max_steps": s.max_steps,
                    "analyst": s.analyst,
                    "bytes": s.size_bytes,
                    "description": s.description,
                }
                for s in self._skills
            ],
            "dropped": list(self._dropped),
        }
