"""Read-only Valheim dedicated server BepInEx mod inspector and Strata LLM tool service."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from moneypenny.brain import LlmClient
    from moneypenny.config import ValheimSettings

log = logging.getLogger("moneypenny.valheim")

_MAX_LOG_BYTES = 2_097_152  # 2 MiB
_MAX_DLL_BYTES = 8_388_608  # 8 MiB

_SEMVER_RE = re.compile(r"^\d+\.\d+(?:\.\d+){0,2}(?:-[0-9A-Za-z.\-]+)?$")
_GUID_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,120}$")
_PASSWORD_RE = re.compile(r"(-password\s+)\S+", flags=re.IGNORECASE)

_BOOT_MARKER_RE = re.compile(r"\[Message:\s*BepInEx\]\s*Chainloader (?:ready|started)")
_BEPINEX_VER_RE = re.compile(r"\[Message:\s*BepInEx\]\s*BepInEx\s+([0-9][0-9A-Za-z.\-+]+)")
_LOADING_RE = re.compile(
    r"\[Info\s*:\s*BepInEx\]\s*Loading\s*\[(.+?)\s+([0-9][0-9A-Za-z.\-+]*)\]\s*\(([^)]+)\)"
)
_STARTUP_COMPLETE_RE = re.compile(r"\[Message:\s*BepInEx\]\s*Chainloader startup complete\s*\(([^)]+)\)")
_ISSUE_RE = re.compile(r"\[(?:Warning|Error)\s*:\s*BepInEx\]\s*(.+)")

_PE_VERSION_KEYS = ("ProductVersion", "FileVersion", "Assembly Version")


def _redact_secrets(text: str) -> str:
    return _PASSWORD_RE.sub(r"\1[REDACTED]", text)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        resolved_child = child.resolve(strict=False)
        resolved_parent = parent.resolve(strict=False)
        rel = resolved_child.relative_to(resolved_parent)
    except (OSError, ValueError):
        return False
    return ".." not in rel.parts


def _normalize_pe_version(raw: str) -> str:
    cleaned = raw.strip().split("+", 1)[0].strip()
    if not cleaned:
        return ""
    segments = (
        [seg.strip() for seg in cleaned.split(".") if seg.strip()]
        if any(ch.isdigit() for ch in cleaned)
        else []
    )
    if len(segments) >= 2 and all(seg.isdigit() for seg in segments[:4]):
        nums = [str(int(seg)) for seg in segments[:4]]
        joined = ".".join(nums)
        if joined == "4.0.0.0" or joined in ("0.0.0.0", "0.0.0"):
            return ""
        if len(nums) == 4 and nums[3] == "0":
            return ".".join(nums[:3])
        return joined
    if cleaned in ("0.0.0.0", "0.0.0", "4.0.0.0"):
        return ""
    if _SEMVER_RE.match(cleaned):
        return cleaned
    return ""


def _read_ser_string(data: bytes, offset: int) -> tuple[str, int] | None:
    if offset >= len(data):
        return None
    b0 = data[offset]
    if b0 == 0xFF:
        return None
    if b0 < 0x80:
        str_len = b0
        cursor = offset + 1
    elif 0x80 <= b0 <= 0xBF:
        if offset + 1 >= len(data):
            return None
        str_len = ((b0 & 0x3F) << 8) | data[offset + 1]
        cursor = offset + 2
    else:
        return None

    if str_len == 0 or str_len > 512 or cursor + str_len > len(data):
        return None
    raw = data[cursor : cursor + str_len]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 32 for ch in text):
        return None
    return text, cursor + str_len


def extract_bepin_plugins(dll_bytes: bytes) -> list[tuple[str, str, str]]:
    """Scan ECMA-335 CustomAttribute blobs for (GUID, Name, Version) 3-string constructors."""
    found: list[tuple[str, str, str]] = []
    pos = 0
    total = len(dll_bytes)
    while pos < total:
        idx = dll_bytes.find(b"\x01\x00", pos)
        if idx == -1:
            break
        cursor = idx + 2
        guid_res = _read_ser_string(dll_bytes, cursor)
        if guid_res is None:
            pos = idx + 1
            continue
        guid, cursor = guid_res
        if not _GUID_RE.match(guid):
            pos = idx + 1
            continue

        name_res = _read_ser_string(dll_bytes, cursor)
        if name_res is None:
            pos = idx + 1
            continue
        name, cursor = name_res
        if not name.strip() or len(name) > 120:
            pos = idx + 1
            continue

        ver_res = _read_ser_string(dll_bytes, cursor)
        if ver_res is None:
            pos = idx + 1
            continue
        version, cursor = ver_res
        if not _SEMVER_RE.match(version):
            pos = idx + 1
            continue

        if cursor + 2 > total or dll_bytes[cursor : cursor + 2] != b"\x00\x00":
            pos = idx + 1
            continue

        found.append((guid.strip(), name.strip(), version.strip()))
        pos = cursor + 2

    return list(dict.fromkeys(found))


def extract_pe_version(dll_bytes: bytes) -> str:
    """Extract normalized version from PE VS_VERSION_INFO UTF-16LE fields."""
    if not dll_bytes:
        return ""
    total = len(dll_bytes)
    for key in _PE_VERSION_KEYS:
        marker = (key + "\x00").encode("utf-16-le")
        search_from = 0
        while search_from < total:
            idx = dll_bytes.find(marker, search_from)
            if idx == -1:
                break
            cursor = idx + len(marker)
            pad_limit = min(total, cursor + 8)
            while cursor < pad_limit and dll_bytes[cursor] == 0:
                cursor += 1
            end = cursor
            max_end = min(total - 1, cursor + 128)
            while end < max_end:
                if dll_bytes[end] == 0 and dll_bytes[end + 1] == 0:
                    break
                end += 2
            if end > cursor and (end - cursor) % 2 == 0:
                try:
                    raw = dll_bytes[cursor:end].decode("utf-16-le")
                except UnicodeDecodeError:
                    raw = ""
                normalized = _normalize_pe_version(raw)
                if normalized:
                    return normalized
            search_from = idx + len(marker)
    return ""


def parse_bepinex_log(log_text: str) -> dict[str, Any]:
    """Parse the latest boot session from BepInEx/LogOutput.log."""
    lines = log_text.splitlines()
    if not lines:
        return {
            "bepinex_version": "",
            "loaded_mods": [],
            "startup_complete": "",
            "issues": [],
            "boot_count": 0,
        }

    marker_indices = [idx for idx, line in enumerate(lines) if _BOOT_MARKER_RE.search(line)]
    boot_clusters: list[int] = []
    last_cluster_marker = -100
    for idx in marker_indices:
        if not boot_clusters or (idx - last_cluster_marker) > 5:
            boot_clusters.append(idx)
        last_cluster_marker = idx

    latest_start = boot_clusters[-1] if boot_clusters else 0
    prev_floor = (boot_clusters[-2] + 1) if len(boot_clusters) >= 2 else 0
    header_start = max(prev_floor, latest_start - 30)

    bepinex_version = ""
    for line in lines[header_start : min(len(lines), latest_start + 15)]:
        m_ver = _BEPINEX_VER_RE.search(line)
        if m_ver:
            bepinex_version = m_ver.group(1).strip()

    loaded_mods: list[dict[str, str]] = []
    seen_loaded: set[tuple[str, str, str]] = set()
    startup_complete = ""
    issues: list[str] = []

    for line in lines[latest_start:]:
        m_load = _LOADING_RE.search(line)
        if m_load:
            name = m_load.group(1).strip()
            version = m_load.group(2).strip()
            guid_hint = _redact_secrets(m_load.group(3).strip())
            key = (name, version, guid_hint)
            if key not in seen_loaded:
                seen_loaded.add(key)
                loaded_mods.append({"name": name, "version": version, "info": guid_hint})
            continue

        m_done = _STARTUP_COMPLETE_RE.search(line)
        if m_done:
            startup_complete = m_done.group(1).strip()
            continue

        m_issue = _ISSUE_RE.search(line)
        if m_issue and len(issues) < 20:
            cleaned_issue = _redact_secrets(m_issue.group(1).strip())
            if cleaned_issue:
                issues.append(cleaned_issue)

    return {
        "bepinex_version": bepinex_version,
        "loaded_mods": loaded_mods,
        "startup_complete": startup_complete,
        "issues": issues,
        "boot_count": len(boot_clusters),
    }


def _read_tail_text(path: Path, max_bytes: int = _MAX_LOG_BYTES) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read(max_bytes)
                text = raw.decode("utf-8", errors="replace")
                return text.split("\n", 1)[-1] if "\n" in text else text
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError as exc:
        log.warning("Failed reading log %s: %s", path, exc)
        return ""


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file() or path.stat().st_size > 262_144:
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Failed reading manifest %s: %s", path, exc)
        return {}


def _read_dll_bounded(path: Path) -> bytes:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_DLL_BYTES:
            return b""
        return path.read_bytes()
    except OSError as exc:
        log.warning("Failed reading DLL %s: %s", path, exc)
        return b""


def _collect_dlls(entry_path: Path, bepinex_dir: Path) -> list[Path]:
    if not _is_within(entry_path, bepinex_dir):
        return []
    if entry_path.is_file():
        return [entry_path] if entry_path.suffix.lower() == ".dll" else []
    if not entry_path.is_dir():
        return []
    dlls: list[Path] = []
    try:
        for candidate in sorted(entry_path.rglob("*.dll"), key=lambda p: p.as_posix().lower()):
            if _is_within(candidate, bepinex_dir) and candidate.is_file():
                dlls.append(candidate)
    except OSError as exc:
        log.warning("Failed enumerating DLLs under %s: %s", entry_path, exc)
    return dlls


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _match_loaded_log(
    candidates: list[str],
    loaded_mods: list[dict[str, str]],
) -> dict[str, str] | None:
    norm_candidates = {_norm_key(c) for c in candidates if c and _norm_key(c)}
    if not norm_candidates:
        return None
    for item in loaded_mods:
        name_k = _norm_key(item.get("name", ""))
        info_k = _norm_key(item.get("info", ""))
        if name_k in norm_candidates or info_k in norm_candidates:
            return item
        for ck in norm_candidates:
            if len(ck) >= 4 and (ck in info_k or info_k in ck):
                return item
    return None


def scan_valheim_bepinex(server_dir: Path, filter_query: str = "") -> dict[str, Any]:
    """Scan BepInEx/LogOutput.log and BepInEx/plugins/ under a Valheim dedicated server directory."""
    resolved_server = server_dir.resolve(strict=False)
    if not resolved_server.is_dir():
        return {
            "error": f"Valheim server directory does not exist: {server_dir}",
            "server_dir": str(server_dir),
            "bepinex_version": "",
            "mods": [],
            "libraries": [],
            "total_mods": 0,
            "total_libraries": 0,
        }

    bepinex_dir = resolved_server / "BepInEx"
    if not _is_within(bepinex_dir, resolved_server) or not bepinex_dir.is_dir():
        return {
            "error": f"BepInEx directory not found under {resolved_server}",
            "server_dir": str(resolved_server),
            "bepinex_version": "",
            "mods": [],
            "libraries": [],
            "total_mods": 0,
            "total_libraries": 0,
        }

    log_path = bepinex_dir / "LogOutput.log"
    log_present = _is_within(log_path, bepinex_dir) and log_path.is_file()
    log_info = parse_bepinex_log(_read_tail_text(log_path)) if log_present else parse_bepinex_log("")
    loaded_mods: list[dict[str, str]] = list(log_info.get("loaded_mods") or [])
    matched_log_keys: set[tuple[str, str, str]] = set()

    plugins_dir = bepinex_dir / "plugins"
    mods: list[dict[str, Any]] = []
    libraries: list[dict[str, Any]] = []

    if _is_within(plugins_dir, bepinex_dir) and plugins_dir.is_dir():
        try:
            entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            log.warning("Failed listing %s: %s", plugins_dir, exc)
            entries = []

        for entry in entries:
            if not _is_within(entry, bepinex_dir):
                continue
            if entry.is_file() and entry.suffix.lower() != ".dll":
                continue
            manifest = _read_manifest(entry / "manifest.json") if entry.is_dir() else {}
            manifest_name = str(manifest.get("name") or "").strip()
            manifest_ver = str(manifest.get("version_number") or "").strip()
            dlls = _collect_dlls(entry, bepinex_dir)
            if not dlls and not manifest_name:
                continue

            if not dlls and manifest_name:
                log_match = _match_loaded_log([manifest_name, entry.name], loaded_mods)
                if log_match:
                    matched_log_keys.add((log_match["name"], log_match["version"], log_match["info"]))
                mods.append(
                    {
                        "name": (log_match or {}).get("name") or manifest_name,
                        "guid": (log_match or {}).get("info") or "",
                        "version": (log_match or {}).get("version") or manifest_ver or "unknown",
                        "status": "loaded" if log_match else ("unloaded" if log_present else "unknown"),
                        "entry": entry.name,
                        "dll": "",
                        "source": "log" if log_match else "manifest",
                        "log_version": (log_match or {}).get("version", ""),
                        "bepin_version": "",
                        "manifest_version": manifest_ver,
                        "pe_version": "",
                    }
                )
                continue

            entry_plugins_found = False
            pending_entry_libs: list[dict[str, Any]] = []
            for dll_path in dlls:
                dll_bytes = _read_dll_bounded(dll_path)
                bepin_attrs = extract_bepin_plugins(dll_bytes)
                pe_ver = extract_pe_version(dll_bytes)
                rel_dll = dll_path.relative_to(plugins_dir.resolve(strict=False)).as_posix()

                if bepin_attrs:
                    entry_plugins_found = True
                    for guid, plugin_name, attr_ver in bepin_attrs:
                        log_match = _match_loaded_log(
                            [plugin_name, guid, dll_path.stem, entry.name, manifest_name],
                            loaded_mods,
                        )
                        if log_match:
                            matched_log_keys.add((log_match["name"], log_match["version"], log_match["info"]))
                        best_ver = (
                            (log_match or {}).get("version")
                            or attr_ver
                            or (manifest_ver if len(dlls) == 1 else "")
                            or pe_ver
                            or "unknown"
                        )
                        if (log_match or {}).get("version"):
                            source = "log"
                        elif attr_ver:
                            source = "bepinex_attribute"
                        elif manifest_ver and len(dlls) == 1:
                            source = "manifest"
                        elif pe_ver:
                            source = "pe"
                        else:
                            source = "unknown"
                        mods.append(
                            {
                                "name": plugin_name or manifest_name or dll_path.stem,
                                "guid": guid,
                                "version": best_ver,
                                "status": "loaded" if log_match else ("unloaded" if log_present else "installed"),
                                "entry": entry.name,
                                "dll": rel_dll,
                                "source": source,
                                "log_version": (log_match or {}).get("version", ""),
                                "bepin_version": attr_ver,
                                "manifest_version": manifest_ver,
                                "pe_version": pe_ver,
                            }
                        )
                else:
                    log_match = _match_loaded_log([dll_path.stem], loaded_mods)
                    if log_match:
                        entry_plugins_found = True
                        matched_log_keys.add((log_match["name"], log_match["version"], log_match["info"]))
                        mods.append(
                            {
                                "name": log_match["name"],
                                "guid": log_match["info"],
                                "version": log_match["version"] or manifest_ver or pe_ver or "unknown",
                                "status": "loaded",
                                "entry": entry.name,
                                "dll": rel_dll,
                                "source": "log",
                                "log_version": log_match["version"],
                                "bepin_version": "",
                                "manifest_version": manifest_ver,
                                "pe_version": pe_ver,
                            }
                        )
                    else:
                        pending_entry_libs.append(
                            {
                                "name": dll_path.stem,
                                "guid": "",
                                "version": pe_ver or (manifest_ver if len(dlls) == 1 else "") or "unknown",
                                "status": "library",
                                "entry": entry.name,
                                "dll": rel_dll,
                                "source": "pe" if pe_ver else ("manifest" if manifest_ver else "filename"),
                                "log_version": "",
                                "bepin_version": "",
                                "manifest_version": manifest_ver,
                                "pe_version": pe_ver,
                            }
                        )

            if not entry_plugins_found and len(pending_entry_libs) == 1 and manifest_name:
                only_mod = pending_entry_libs[0]
                log_match = _match_loaded_log([manifest_name, entry.name, only_mod["name"]], loaded_mods)
                if log_match:
                    matched_log_keys.add((log_match["name"], log_match["version"], log_match["info"]))
                only_mod["name"] = (log_match or {}).get("name") or manifest_name
                only_mod["guid"] = (log_match or {}).get("info") or ""
                only_mod["version"] = (
                    (log_match or {}).get("version") or manifest_ver or only_mod["pe_version"] or "unknown"
                )
                only_mod["status"] = "loaded" if log_match else ("unloaded" if log_present else "installed")
                only_mod["source"] = (
                    "log" if (log_match or {}).get("version") else ("manifest" if manifest_ver else only_mod["source"])
                )
                mods.append(only_mod)
            else:
                libraries.extend(pending_entry_libs)

    for item in loaded_mods:
        key = (item["name"], item["version"], item["info"])
        if key not in matched_log_keys:
            mods.append(
                {
                    "name": item["name"],
                    "guid": item["info"],
                    "version": item["version"],
                    "status": "loaded",
                    "entry": "",
                    "dll": "",
                    "source": "log",
                    "log_version": item["version"],
                    "bepin_version": "",
                    "manifest_version": "",
                    "pe_version": "",
                }
            )

    mods.sort(key=lambda m: (str(m.get("name") or "").lower(), str(m.get("guid") or "").lower()))
    libraries.sort(key=lambda m: (str(m.get("name") or "").lower(), str(m.get("dll") or "").lower()))

    fq = filter_query.strip().lower()
    if fq:
        mods_out = [
            m
            for m in mods
            if fq in str(m.get("name", "")).lower()
            or fq in str(m.get("guid", "")).lower()
            or fq in str(m.get("entry", "")).lower()
            or fq in str(m.get("dll", "")).lower()
        ]
        libs_out = [
            lib
            for lib in libraries
            if fq in str(lib.get("name", "")).lower()
            or fq in str(lib.get("entry", "")).lower()
            or fq in str(lib.get("dll", "")).lower()
        ]
    else:
        mods_out = mods
        libs_out = libraries

    return {
        "server_dir": str(resolved_server),
        "bepinex_version": str(log_info.get("bepinex_version") or ""),
        "log_present": log_present,
        "startup_complete": str(log_info.get("startup_complete") or ""),
        "boot_count": int(log_info.get("boot_count") or 0),
        "issues": list(log_info.get("issues") or []),
        "filter": filter_query.strip(),
        "total_mods": len(mods),
        "total_libraries": len(libraries),
        "mods": mods_out,
        "libraries": libs_out,
    }


def inspect_plugin_entry(server_dir: Path, entry_name: str) -> dict[str, Any]:
    """Inspect a single plugin folder or DLL in BepInEx/plugins/ with full manifest, DLL, and log context."""
    cleaned_entry = entry_name.strip()
    if not cleaned_entry or "/" in cleaned_entry or "\\" in cleaned_entry or ".." in cleaned_entry:
        return {"error": f"Invalid plugin entry name: {entry_name!r}"}

    resolved_server = server_dir.resolve(strict=False)
    bepinex_dir = resolved_server / "BepInEx"
    plugins_dir = bepinex_dir / "plugins"
    if not _is_within(plugins_dir, resolved_server) or not plugins_dir.is_dir():
        return {"error": f"BepInEx/plugins directory not found under {resolved_server}"}

    target = plugins_dir / cleaned_entry
    if not _is_within(target, plugins_dir):
        return {"error": f"Plugin entry escapes BepInEx/plugins: {cleaned_entry}"}

    if not target.exists():
        lower_lookup = cleaned_entry.lower()
        matched_child: Path | None = None
        try:
            for child in plugins_dir.iterdir():
                if _is_within(child, plugins_dir) and child.name.lower() == lower_lookup:
                    matched_child = child
                    break
        except OSError as exc:
            log.warning("Failed scanning plugins directory %s: %s", plugins_dir, exc)
        if matched_child is None:
            return {"error": f"Plugin entry not found in BepInEx/plugins/: {cleaned_entry}"}
        target = matched_child

    manifest = _read_manifest(target / "manifest.json") if target.is_dir() else {}
    dlls = _collect_dlls(target, bepinex_dir)
    log_path = bepinex_dir / "LogOutput.log"
    log_info = (
        parse_bepinex_log(_read_tail_text(log_path))
        if (_is_within(log_path, bepinex_dir) and log_path.is_file())
        else parse_bepinex_log("")
    )
    loaded_mods: list[dict[str, str]] = list(log_info.get("loaded_mods") or [])

    dll_details: list[dict[str, Any]] = []
    match_tokens = [target.name, target.stem, str(manifest.get("name") or "")]
    for dll_path in dlls:
        dll_bytes = _read_dll_bounded(dll_path)
        plugins_meta = [
            {"guid": g, "name": n, "version": v} for g, n, v in extract_bepin_plugins(dll_bytes)
        ]
        for meta in plugins_meta:
            match_tokens.extend([meta["name"], meta["guid"]])
        match_tokens.append(dll_path.stem)
        dll_details.append(
            {
                "dll": dll_path.relative_to(plugins_dir.resolve(strict=False)).as_posix(),
                "size_bytes": dll_path.stat().st_size if dll_path.is_file() else 0,
                "pe_version": extract_pe_version(dll_bytes),
                "bepinex_plugins": plugins_meta,
            }
        )

    norm_tokens = {_norm_key(tok) for tok in match_tokens if tok and _norm_key(tok)}
    log_matches = [
        item
        for item in loaded_mods
        if _norm_key(item.get("name", "")) in norm_tokens
        or _norm_key(item.get("info", "")) in norm_tokens
        or any(len(t) >= 4 and t in _norm_key(item.get("info", "")) for t in norm_tokens)
    ]

    issues = [
        issue
        for issue in (log_info.get("issues") or [])
        if any(tok.lower() in issue.lower() for tok in match_tokens if tok.strip())
    ]

    return {
        "entry": target.name,
        "kind": "directory" if target.is_dir() else "dll",
        "bepinex_version": str(log_info.get("bepinex_version") or ""),
        "manifest": {
            "name": str(manifest.get("name") or ""),
            "version_number": str(manifest.get("version_number") or ""),
            "website_url": str(manifest.get("website_url") or ""),
            "description": str(manifest.get("description") or ""),
            "dependencies": list(manifest.get("dependencies") or []),
        }
        if manifest
        else None,
        "dlls": dll_details,
        "log_matches": log_matches,
        "related_issues": issues[:10],
    }


VALHEIM_STRATA_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_valheim_dedicated_server",
            "description": (
                "Inspect the Valheim dedicated server BepInEx/LogOutput.log (latest boot) and "
                "BepInEx/plugins/ directory to return the BepInEx loader version and all installed "
                "mods with exact version numbers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "string",
                        "description": "Optional case-insensitive mod name, GUID, or folder filter.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_valheim_plugin_detail",
            "description": (
                "Inspect a single plugin folder or DLL in BepInEx/plugins/ for manifest.json metadata, "
                "dependencies, DLL versions, and latest Chainloader log matches."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "entry": {
                        "type": "string",
                        "description": "Exact folder name or .dll filename inside BepInEx/plugins/.",
                    }
                },
                "required": ["entry"],
            },
        },
    },
]

_VALHEIM_SYSTEM_PROMPT = (
    "You are Colonel Moneypenny inspecting the Beardforce Valheim dedicated server. "
    "Always call `inspect_valheim_dedicated_server` (and `inspect_valheim_plugin_detail` if asked "
    "for a specific plugin's dependencies or details). Report exact mod names and version numbers "
    "strictly from the tool output; never guess, round, or omit versions. When listing all mods, start "
    "with a single header line showing the BepInEx version and total mod count, followed by one concise "
    "line per mod in `Name - Version` format (noting library DLLs or any unloaded/failed plugins). "
    "Do not use markdown tables so TeamSpeak 6 chat renders cleanly. When asked a specific question, "
    "answer directly and concisely with exact versions."
)


def _format_fallback_scan(scan: dict[str, Any]) -> str:
    if scan.get("error"):
        return str(scan["error"])
    bep_ver = str(scan.get("bepinex_version") or "unknown")
    mods = list(scan.get("mods") or [])
    libs = list(scan.get("libraries") or [])
    total_mods = int(scan.get("total_mods") or len(mods))
    flt = str(scan.get("filter") or "")

    header = f"Valheim BepInEx {bep_ver} - {total_mods} mod(s)"
    if flt:
        header += f" (showing {len(mods)} matching '{flt}')"
    if libs:
        header += f" + {len(libs)} library DLL(s)"
    lines = [header]

    for mod in mods:
        name = str(mod.get("name") or mod.get("entry") or "Unknown")
        ver = str(mod.get("version") or "unknown")
        status = str(mod.get("status") or "")
        suffix = " [not in latest log]" if status == "unloaded" else ""
        lines.append(f"{name} - {ver}{suffix}")

    for lib in libs:
        name = str(lib.get("name") or lib.get("dll") or "Library")
        ver = str(lib.get("version") or "unknown")
        lines.append(f"{name} - {ver} [library DLL]")

    return _redact_secrets("\n".join(lines))


class ValheimModService:
    """Read-only Valheim dedicated server mod inspection service backed by Strata LLM tools."""

    def __init__(self, settings: ValheimSettings, llm: LlmClient) -> None:
        self.settings = settings
        self.llm = llm

    def _server_dir(self) -> Path | None:
        raw = self.settings.server_dir.strip() or os.environ.get("VALHEIM_SERVER_DIR", "").strip()
        if not raw:
            return None
        return Path(raw)

    def _strata_target(self) -> tuple[str, str]:
        url = self.settings.strata_url.strip() or os.environ.get("STRATA_URL", "").strip()
        model = self.settings.strata_model.strip() or os.environ.get("STRATA_MODEL", "").strip()
        return url, model

    async def _execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        server_dir = self._server_dir()
        if server_dir is None:
            return json.dumps({"error": "VALHEIM_SERVER_DIR is not configured."}, ensure_ascii=True)
        if tool_name == "inspect_valheim_dedicated_server":
            flt = str(arguments.get("filter") or "").strip()
            result = await asyncio.to_thread(scan_valheim_bepinex, server_dir, flt)
            return json.dumps(result, ensure_ascii=True)
        if tool_name == "inspect_valheim_plugin_detail":
            entry = str(arguments.get("entry") or "").strip()
            result = await asyncio.to_thread(inspect_plugin_entry, server_dir, entry)
            return json.dumps(result, ensure_ascii=True)
        return json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=True)

    async def query_mods(self, query: str = "") -> str:
        server_dir = self._server_dir()
        if server_dir is None:
            return (
                "Valheim server directory is not configured. Set Settings -> Valheim Server Dir "
                "or VALHEIM_SERVER_DIR in secrets.env."
            )
        if not server_dir.is_dir():
            return f"Valheim server directory does not exist: {server_dir}"

        cleaned_query = query.strip()
        strata_url, strata_model = self._strata_target()
        prompt = (
            cleaned_query
            if cleaned_query
            else (
                "Inspect the Valheim dedicated server and list the BepInEx version and "
                "all installed mods with exact versions."
            )
        )

        if strata_url or self.llm.settings.enabled:
            try:
                reply = await self.llm.chat_with_tools(
                    prompt,
                    tools=VALHEIM_STRATA_TOOLS,
                    tool_executor=self._execute_tool,
                    system_prompt=_VALHEIM_SYSTEM_PROMPT,
                    target_url=strata_url,
                    target_model=strata_model,
                    require_first_tool=True,
                    max_rounds=3,
                    max_tokens=2048,
                    temperature=0.1,
                )
                if (
                    reply
                    and not reply.startswith("Unable to reach LLM backend")
                    and reply != "AI assistant is disabled in settings."
                ):
                    return _redact_secrets(reply)
            except Exception as exc:
                log.warning("Valheim Strata tool query failed, falling back to deterministic scan: %s", exc)

        scan = await asyncio.to_thread(scan_valheim_bepinex, server_dir, cleaned_query)
        return _format_fallback_scan(scan)
