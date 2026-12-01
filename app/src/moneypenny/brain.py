"""OpenAI-compatible /v1 LLM client supporting both host Ollama and llama-server + llama-swap.

Features:
- KV-cache prefix reuse (`cache_prompt: true` for llama-server)
- Primary -> fallback failover + `!analyst` 31B delegate
- Built-in `/v1/embeddings` and optional llama-server `/rerank`
- Rolling per-user conversation memory with configurable inactivity TTL + `!newchat`
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from moneypenny.config import LlmSettings, Secrets

log = logging.getLogger(__name__)


@dataclass
class _Turn:
    role: str
    content: str
    ts: float = field(default_factory=time.time)


class ConversationMemory:
    def __init__(self, ttl_hours: float = 4.0, max_turns: int = 16) -> None:
        self.ttl_seconds = ttl_hours * 3600.0
        self.max_turns = max_turns
        self._sessions: dict[str, list[_Turn]] = {}

    def get(self, key: str) -> list[dict[str, str]]:
        turns = self._sessions.get(key)
        if not turns:
            return []
        now = time.time()
        if (now - turns[-1].ts) > self.ttl_seconds:
            self._sessions.pop(key, None)
            return []
        return [{"role": t.role, "content": t.content} for t in turns]

    def append(self, key: str, user_msg: str, assistant_msg: str) -> None:
        turns = self._sessions.setdefault(key, [])
        now = time.time()
        turns.append(_Turn("user", user_msg, now))
        turns.append(_Turn("assistant", assistant_msg, now))
        if len(turns) > self.max_turns * 2:
            self._sessions[key] = turns[-(self.max_turns * 2) :]

    def reset(self, key: str) -> None:
        self._sessions.pop(key, None)


class LlmClient:
    def __init__(self, settings: LlmSettings, secrets: Secrets) -> None:
        self.settings = settings
        self.secrets = secrets
        self.memory = ConversationMemory(ttl_hours=settings.history_ttl_hours)
        self._client = httpx.AsyncClient(timeout=60.0)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.secrets.llm_api_key:
            headers["Authorization"] = f"Bearer {self.secrets.llm_api_key}"
        return headers

    def _base_v1(self, url: str) -> str:
        u = url.strip().rstrip("/")
        if not u:
            return ""
        return u if u.endswith("/v1") else f"{u}/v1"

    async def chat(
        self,
        prompt: str,
        *,
        session_key: str,
        context_blocks: list[str] | None = None,
        analyst: bool = False,
        fresh: bool = False,
    ) -> str:
        if not self.settings.enabled:
            return "AI assistant is disabled in settings."
        if fresh:
            self.memory.reset(session_key)

        system_parts = [self.settings.persona_prompt]
        if analyst:
            system_parts.append(
                "You are operating in ANALYST mode. Deliver structured intelligence, "
                "explicit assumptions, source citations, and concrete recommendations."
            )
        if context_blocks:
            joined = "\n\n---\n\n".join(context_blocks)
            system_parts.append(f"Authoritative org context:\n\n{joined}")

        messages: list[dict[str, str]] = [{"role": "system", "content": "\n\n".join(system_parts)}]
        messages.extend(self.memory.get(session_key))
        messages.append({"role": "user", "content": prompt})

        targets: list[tuple[str, str]] = []
        if analyst and self.settings.analyst_enabled and self.settings.analyst_url:
            targets.append((self.settings.analyst_url, self.settings.analyst_model))
        targets.append((self.settings.primary_url, self.settings.primary_model))
        if self.settings.fallback_url and self.settings.fallback_model:
            targets.append((self.settings.fallback_url, self.settings.fallback_model))

        last_err = "No LLM endpoint configured."
        for raw_url, model in targets:
            base = self._base_v1(raw_url)
            if not base or not model:
                continue
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": self.settings.temperature,
                "max_tokens": self.settings.max_tokens,
            }
            if self.settings.cache_prompt and self.settings.backend in ("auto", "llama_server"):
                payload["cache_prompt"] = True
            try:
                res = await self._client.post(
                    f"{base}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                )
                if res.status_code == 200:
                    data = res.json()
                    choices = data.get("choices") or []
                    if choices:
                        content = str(choices[0].get("message", {}).get("content") or "").strip()
                        if content:
                            self.memory.append(session_key, prompt, content)
                            return content
                last_err = f"HTTP {res.status_code} from {base}"
            except Exception as exc:
                last_err = str(exc)
                log.warning("LLM target %s (%s) failed: %s", base, model, exc)

        return f"Unable to reach LLM backend ({last_err})."

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        base = self._base_v1(self.settings.embedding_url)
        if not base or not self.settings.embedding_model or not texts:
            return None
        try:
            res = await self._client.post(
                f"{base}/embeddings",
                headers=self._headers(),
                json={"model": self.settings.embedding_model, "input": texts},
                timeout=20.0,
            )
            if res.status_code != 200:
                return None
            data = res.json().get("data") or []
            data.sort(key=lambda item: int(item.get("index", 0)))
            vectors = [list(item["embedding"]) for item in data if "embedding" in item]
            return vectors if len(vectors) == len(texts) else None
        except Exception as exc:
            log.debug("Embedding call failed (falling back to FTS5 BM25): %s", exc)
            return None

    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[int] | None:
        """Optional llama-server `/rerank` cross-encoder pass; returns sorted doc indices."""
        url = self.settings.rerank_url.strip().rstrip("/")
        if not url or not documents:
            return None
        endpoint = url if url.endswith("/rerank") else f"{url}/rerank"
        try:
            res = await self._client.post(
                endpoint,
                headers=self._headers(),
                json={
                    "model": self.settings.rerank_model or "rerank",
                    "query": query,
                    "documents": documents,
                    "top_n": min(top_n, len(documents)),
                },
                timeout=10.0,
            )
            if res.status_code != 200:
                return None
            results = res.json().get("results") or []
            results.sort(key=lambda r: -float(r.get("relevance_score", 0.0)))
            return [int(r["index"]) for r in results if "index" in r]
        except Exception as exc:
            log.debug("Rerank skipped: %s", exc)
            return None

    async def health(self) -> dict[str, Any]:
        base = self._base_v1(self.settings.primary_url)
        if not base:
            return {"ok": False, "url": ""}
        try:
            res = await self._client.get(f"{base}/models", headers=self._headers(), timeout=3.0)
            return {"ok": res.status_code == 200, "url": base, "model": self.settings.primary_model}
        except Exception as exc:
            return {"ok": False, "url": base, "error": str(exc)}

    async def close(self) -> None:
        await self._client.aclose()
