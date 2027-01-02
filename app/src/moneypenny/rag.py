"""Rank-gated Doctrine RAG store, Pandoc/Typst exporter, and symlink-safe TS6 file-drop poller."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from moneypenny.brain import LlmClient
from moneypenny.config import AppSettings, RagSettings
from moneypenny.db.hybrid import HybridHit
from moneypenny.db.store import Database
from moneypenny.music import AUDIO_EXTENSIONS
from moneypenny.rights import Identity, RightsEvaluator

log = logging.getLogger(__name__)

_SAFE_DOC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,180}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)


@dataclass(slots=True)
class ParsedDoc:
    title: str
    classification: str
    tags: list[str]
    valid_until: str | None
    body: str
    valid_from: str | None = None


def safe_doctrine_name(name: str) -> str | None:
    """Validate relative doctrine path (owner invariant: blocks traversal, null bytes, leading /)."""
    n = name.strip().replace("\\", "/")
    if not n or n.startswith("/") or ".." in n.split("/") or "\x00" in n:
        return None
    if not _SAFE_DOC_NAME.match(n):
        return None
    if not n.lower().endswith(".md"):
        n = f"{n}.md"
    return n


def parse_frontmatter(raw: str, default_classification: str = "unclassified") -> ParsedDoc:
    text = raw.lstrip("\ufeff")
    meta: dict[str, Any] = {}
    body = text
    m = _FRONTMATTER_RE.match(text)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
            if isinstance(loaded, dict):
                meta = loaded
        except yaml.YAMLError:
            meta = {}
        body = m.group(2)

    title = str(meta.get("title") or "").strip()
    if not title:
        hm = _HEADING_RE.search(body)
        title = hm.group(2).strip() if hm else ""

    classification = str(meta.get("classification") or default_classification).strip().lower()
    if classification == "secret":
        classification = "classified"
    raw_tags = meta.get("tags") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []
    valid_from = str(meta["valid_from"]).strip() if meta.get("valid_from") else None
    valid_until = str(meta["valid_until"]).strip() if meta.get("valid_until") else None
    return ParsedDoc(
        title=title,
        classification=classification or default_classification,
        tags=tags,
        valid_until=valid_until,
        body=body.strip(),
        valid_from=valid_from,
    )


def chunk_markdown(body: str, max_chars: int = 1200) -> list[dict[str, str]]:
    """Heading-first Markdown chunker keeping semantic sections intact."""
    if not body.strip():
        return []
    sections: list[tuple[str, str]] = []
    current_heading = "Overview"
    current_lines: list[str] = []

    for line in body.splitlines():
        hm = re.match(r"^(#{1,6})\s+(.+)$", line)
        if hm:
            if current_lines:
                sections.append((current_heading, "\n".join(current_lines).strip()))
                current_lines = []
            current_heading = hm.group(2).strip()
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_heading, "\n".join(current_lines).strip()))

    chunks: list[dict[str, str]] = []
    for heading, content in sections:
        if not content:
            continue
        if len(content) <= max_chars:
            chunks.append({"heading": heading, "content": content})
            continue
        paras = [p.strip() for p in re.split(r"\n\s*\n", content) if p.strip()]
        buf = ""
        for para in paras:
            if buf and len(buf) + len(para) + 2 > max_chars:
                chunks.append({"heading": heading, "content": buf})
                buf = para
            else:
                buf = f"{buf}\n\n{para}".strip()
        if buf:
            chunks.append({"heading": heading, "content": buf})
    return chunks


class DoctrineStore:
    """Single ingest & hybrid-search owner for the runtime `doctrine/` corpus."""

    def __init__(
        self,
        doctrine_dir: Path,
        db: Database,
        rights: RightsEvaluator,
        settings: RagSettings,
        llm: LlmClient | None = None,
        *,
        app_settings: AppSettings | None = None,
        npu_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.doctrine_dir = Path(doctrine_dir).resolve()
        self.doctrine_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.rights = rights
        self.settings = settings
        self.llm = llm
        self.app_settings = app_settings
        self._npu_client: httpx.AsyncClient | None = npu_client
        self._owns_npu_client: bool = False

    async def close(self) -> None:
        if self._owns_npu_client and self._npu_client is not None:
            await self._npu_client.aclose()
            self._npu_client = None
            self._owns_npu_client = False

    def safe_path(self, rel_name: str) -> Path | None:
        clean = safe_doctrine_name(rel_name)
        if clean is None:
            return None
        candidate = (self.doctrine_dir / clean).resolve()
        try:
            candidate.relative_to(self.doctrine_dir)
        except ValueError:
            return None
        return candidate

    async def write_and_ingest(self, rel_name: str, markdown_text: str) -> dict[str, Any]:
        target = self.safe_path(rel_name)
        if target is None:
            raise ValueError(f"Invalid doctrine document path: {rel_name!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown_text, encoding="utf-8")
        rel = target.relative_to(self.doctrine_dir).as_posix()
        return await self.ingest_file(rel, markdown_text)

    async def ingest_file(self, rel_source: str, raw_text: str) -> dict[str, Any]:
        parsed = parse_frontmatter(raw_text, self.settings.default_classification)
        chunks = chunk_markdown(parsed.body, max_chars=self.settings.chunk_max_chars)
        sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

        if chunks and self.llm is not None:
            texts = [f"{c['heading']}\n{c['content']}" for c in chunks]
            vecs = await self.llm.embed(texts)
            if vecs:
                for ch, vec in zip(chunks, vecs, strict=True):
                    ch["embedding"] = vec  # type: ignore[assignment]

        count = self.db.replace_doctrine_doc(
            source=rel_source,
            title=parsed.title or rel_source,
            classification=parsed.classification,
            tags=",".join(parsed.tags),
            valid_from=parsed.valid_from,
            valid_until=parsed.valid_until,
            content_sha256=sha,
            total_bytes=len(raw_text.encode("utf-8")),
            chunks=chunks,
        )
        return {
            "source": rel_source,
            "title": parsed.title or rel_source,
            "classification": parsed.classification,
            "chunks": count,
        }

    async def reindex_all(self) -> dict[str, int]:
        indexed = 0
        total_chunks = 0
        seen: set[str] = set()
        for path in sorted(self.doctrine_dir.rglob("*.md")):
            try:
                resolved = path.resolve(strict=True)
                rel = resolved.relative_to(self.doctrine_dir).as_posix()
            except (OSError, ValueError):
                continue
            seen.add(rel)
            text = resolved.read_text(encoding="utf-8", errors="replace")
            info = await self.ingest_file(rel, text)
            indexed += 1
            total_chunks += int(info["chunks"])

        # Prune DB rows whose source file was deleted from disk
        for doc in self.db.list_doctrine_docs(allowed_classifications=None):
            if doc["source"] not in seen:
                self.db.delete_doctrine_doc(doc["source"])

        return {"docs": indexed, "chunks": total_chunks}

    def _npu_rerank_endpoint(self) -> str:
        if self.app_settings is None or not self.app_settings.npu_enabled:
            return ""
        base = self.app_settings.npu_hub_url.strip().rstrip("/")
        if not base:
            return ""
        if base.endswith("/rerank"):
            return base
        if base.endswith("/v1"):
            return f"{base}/rerank"
        return f"{base}/v1/rerank"

    def _get_npu_client(self) -> httpx.AsyncClient:
        if self._npu_client is None:
            timeout_s = float(self.app_settings.npu_timeout_s) if self.app_settings is not None else 5.0
            self._npu_client = httpx.AsyncClient(timeout=timeout_s)
            self._owns_npu_client = True
        return self._npu_client

    async def _npu_rerank(self, query: str, documents: list[str], top_n: int) -> list[int] | None:
        endpoint = self._npu_rerank_endpoint()
        if not endpoint or not documents or self.app_settings is None:
            return None
        timeout_s = float(self.app_settings.npu_timeout_s)
        client = self._get_npu_client()
        try:
            res = await asyncio.wait_for(
                client.post(
                    endpoint,
                    json={
                        "query": query,
                        "documents": documents,
                        "top_n": min(top_n, len(documents)),
                    },
                    timeout=timeout_s,
                ),
                timeout=timeout_s,
            )
            if res.status_code != 200:
                log.debug("NPU rerank returned status=%d from %s; using local RRF", res.status_code, endpoint)
                return None
            payload = res.json()
            if not isinstance(payload, dict):
                return None
            results = payload.get("results")
            if not isinstance(results, list) or not results:
                return None
            scored: list[tuple[float, int]] = []
            for item in results:
                if not isinstance(item, dict) or "index" not in item:
                    return None
                idx_raw = item["index"]
                if isinstance(idx_raw, bool) or not isinstance(idx_raw, int):
                    return None
                if not (0 <= idx_raw < len(documents)):
                    return None
                score_raw = item.get("relevance_score", 0.0)
                if isinstance(score_raw, bool):
                    return None
                score = float(score_raw)
                if not math.isfinite(score):
                    return None
                scored.append((score, idx_raw))
            scored.sort(key=lambda pair: -pair[0])
            order: list[int] = []
            seen: set[int] = set()
            for _, idx in scored:
                if idx not in seen:
                    seen.add(idx)
                    order.append(idx)
            return order if order else None
        except (httpx.HTTPError, TimeoutError, OSError, ValueError, TypeError) as exc:
            log.debug("NPU rerank failed open (using local RRF): %s", exc)
            return None

    async def search(self, query: str, identity: Identity, *, top_k: int | None = None) -> list[HybridHit]:
        allowed = self.rights.allowed_classifications(identity)
        if not allowed:
            return []
        k = top_k or self.settings.top_k
        q_vec: list[float] | None = None
        if self.llm is not None:
            vecs = await self.llm.embed([query], query=True)
            if vecs:
                q_vec = vecs[0]

        use_npu_rerank = bool(self._npu_rerank_endpoint())
        use_llm_rerank = bool(self.llm is not None and self.llm.settings.rerank_url)
        hits = self.db.search_doctrine_hybrid(
            query,
            allowed_classifications=allowed,
            query_embedding=q_vec,
            top_k=k * 2 if (use_npu_rerank or use_llm_rerank) else k,
            rrf_k=self.settings.rrf_k,
        )

        if hits and use_npu_rerank:
            docs = [f"{h.payload.get('heading', '')}\n{h.payload.get('content', '')}" for h in hits]
            order = await self._npu_rerank(query, docs, k)
            if order:
                hits = [hits[i] for i in order if 0 <= i < len(hits)]
        elif hits and use_llm_rerank and self.llm is not None:
            docs = [f"{h.payload.get('heading', '')}\n{h.payload.get('content', '')}" for h in hits]
            order = await self.llm.rerank(query, docs, k)
            if order:
                hits = [hits[i] for i in order if 0 <= i < len(hits)]
        return hits[:k]


async def export_markdown_document(
    markdown_text: str,
    *,
    stem: str,
    fmt: str,
    exports_dir: Path,
) -> Path:
    """Export Markdown to PDF (via Pandoc + Typst) or DOCX with strict path containment."""
    fmt_clean = fmt.strip().lower()
    if fmt_clean not in ("pdf", "docx"):
        raise ValueError("Unsupported export format; expected 'pdf' or 'docx'")
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem.strip())[:80] or "export"
    out_dir = Path(exports_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = (out_dir / f"{safe_stem}.md").resolve()
    out_path = (out_dir / f"{safe_stem}.{fmt_clean}").resolve()
    md_path.relative_to(out_dir)
    out_path.relative_to(out_dir)

    md_path.write_text(markdown_text, encoding="utf-8")
    args = ["pandoc", str(md_path), "-o", str(out_path)]
    if fmt_clean == "pdf":
        args.extend(["--pdf-engine=typst"])

    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"pandoc export failed (rc={proc.returncode}): {stderr.decode(errors='replace').strip()}")
    return out_path


IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


async def wait_for_fs_change(directory: Path, timeout: float = 15.0) -> bool:
    """Wait for a Linux kernel `inotify` write/move/create event (`O4`), or timeout."""
    import ctypes
    import os
    import sys

    if sys.platform != "linux" or not directory.is_dir():
        await asyncio.sleep(timeout)
        return False

    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # IN_NONBLOCK (0o4000 = 2048) | IN_CLOEXEC (0o2000000 = 524288)
        fd = int(libc.inotify_init1(0o2004000))
        if fd < 0:
            await asyncio.sleep(timeout)
            return False
    except Exception:
        await asyncio.sleep(timeout)
        return False

    # IN_CREATE (0x100) | IN_MOVED_TO (0x80) | IN_CLOSE_WRITE (0x08)
    mask = 0x100 | 0x80 | 0x08
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def _on_readable() -> None:
        with ExceptionSuppression():
            os.read(fd, 4096)
        ready.set()

    class ExceptionSuppression:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_: object) -> bool:
            return True

    try:
        dirs = [directory] + [p for p in directory.rglob("*") if p.is_dir() and not p.is_symlink()]
        for d in dirs[:128]:
            libc.inotify_add_watch(fd, str(d).encode("utf-8"), ctypes.c_uint32(mask))
        loop.add_reader(fd, _on_readable)
        try:
            await asyncio.wait_for(ready.wait(), timeout=timeout)
            # Brief 60ms coalesce window so multi-chunk uploads finish flushing
            await asyncio.sleep(0.06)
            return True
        except TimeoutError:
            return False
    finally:
        with ExceptionSuppression():
            loop.remove_reader(fd)
        with ExceptionSuppression():
            os.close(fd)


class FileDropWatcher:
    """Symlink-contained watcher for co-located TeamSpeak 6 `files/` channel drops."""

    def __init__(
        self,
        ts_files_dir: Path | None,
        db: Database,
        doctrine: DoctrineStore,
        music_dir: Path,
        ship_list_filename: str = "Ship_List.md",
        on_ship_list: Any | None = None,
        on_screenshot: Any | None = None,
    ) -> None:
        self.ts_files_dir = ts_files_dir.resolve() if ts_files_dir else None
        self.db = db
        self.doctrine = doctrine
        self.music_dir = music_dir.resolve()
        self.ship_list_filename = ship_list_filename
        self.on_ship_list = on_ship_list
        self.on_screenshot = on_screenshot

    async def poll_once(self) -> list[dict[str, str]]:
        if not self.ts_files_dir or not self.ts_files_dir.is_dir():
            return []
        processed: list[dict[str, str]] = []
        for path in sorted(self.ts_files_dir.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                resolved = path.resolve(strict=True)
                rel = resolved.relative_to(self.ts_files_dir)
            except (OSError, ValueError):
                continue
            stat = resolved.stat()
            file_key = f"{rel.as_posix()}:{stat.st_mtime_ns}:{stat.st_size}"
            if self.db.is_file_ingested(file_key):
                continue

            name = resolved.name
            ext = resolved.suffix.lower()
            if name.lower() == self.ship_list_filename.lower() and self.on_ship_list:
                text = resolved.read_text(encoding="utf-8", errors="replace")
                res = self.on_ship_list(text)
                self.db.mark_ingested_file(file_key, name, "ship_list", str(res))
                processed.append({"name": name, "kind": "ship_list"})
            elif ext == ".md":
                text = resolved.read_text(encoding="utf-8", errors="replace")
                safe_rel = safe_doctrine_name(f"drops/{name}")
                if safe_rel:
                    await self.doctrine.write_and_ingest(safe_rel, text)
                    self.db.mark_ingested_file(file_key, name, "doctrine", safe_rel)
                    processed.append({"name": name, "kind": "doctrine"})
            elif ext in AUDIO_EXTENSIONS:
                drops_music = (self.music_dir / "drops").resolve()
                drops_music.mkdir(parents=True, exist_ok=True)
                dest = (drops_music / Path(name).name).resolve()
                dest.relative_to(self.music_dir)
                shutil.copy2(resolved, dest)
                self.db.mark_ingested_file(file_key, name, "audio", str(dest.name))
                processed.append({"name": name, "kind": "audio"})
            elif ext in IMAGE_MIME_TYPES and self.on_screenshot is not None:
                if not (0 < stat.st_size <= 16 * 1024 * 1024):
                    continue
                img_bytes = resolved.read_bytes()
                ocr_res = await self.on_screenshot(img_bytes, IMAGE_MIME_TYPES[ext], name)
                if ocr_res:
                    self.db.mark_ingested_file(file_key, name, "terminal_ocr", str(ocr_res.get("terminal_name", "")))
                    processed.append({"name": name, "kind": "terminal_ocr"})
        return processed
