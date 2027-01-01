"""OpenAI-compatible /v1 LLM client supporting both host Ollama and llama-server + llama-swap.

Features:
- KV-cache prefix reuse (`cache_prompt: true` for llama-server) + `num_ctx` for Ollama
- Primary -> fallback failover + `!analyst` 31B delegate (`analyst_max_tokens`)
- Safe OpenAI `tools` execution routed back through `BrainDisposer` + `RightsEvaluator`
- Incremental SSE token streaming (`chat_stream`) for ~450 ms time-to-first-voice
- Multimodal vision JSON extraction (`vision_extract_json`) for Star Citizen terminal OCR
- Built-in `/v1/embeddings` and optional llama-server `/rerank`
- Rolling per-user conversation memory with configurable inactivity TTL + `!newchat`
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from moneypenny.config import LlmSettings, Secrets

if TYPE_CHECKING:
    from moneypenny.control import BrainDisposer
    from moneypenny.rights import Identity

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


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
    if fence:
        s = fence.group(1).strip()
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """Remove completed or truncated `<think>...</think>` spans from assistant text."""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned)
    return cleaned.strip()


class LlmClient:
    def __init__(self, settings: LlmSettings, secrets: Secrets) -> None:
        self.settings = settings
        self.secrets = secrets
        self.memory = ConversationMemory(ttl_hours=settings.history_ttl_hours)
        self._client = httpx.AsyncClient(timeout=90.0)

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

    def _build_messages(
        self,
        prompt: str,
        *,
        session_key: str,
        context_blocks: list[str] | None,
        analyst: bool,
        extra_system: str = "",
    ) -> list[dict[str, Any]]:
        system_parts = [self.settings.persona_prompt]
        if analyst:
            system_parts.append(
                "You are operating in ANALYST mode. Deliver structured intelligence, "
                "explicit assumptions, source citations, and concrete recommendations."
            )
        if extra_system.strip():
            system_parts.append(extra_system.strip())
        if context_blocks:
            joined = "\n\n---\n\n".join(context_blocks)
            system_parts.append(
                "Authoritative org context:\n\n"
                "This context is already limited to the caller's clearance. "
                "Quote it and cite the source. If a document is not in this context, "
                "say it is outside their clearance. Do not tell them to use `!ask` or `!analyst`.\n\n"
                f"{joined}"
            )

        messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}]
        messages.extend(self.memory.get(session_key))
        messages.append({"role": "user", "content": prompt})
        return messages

    def _targets(self, *, analyst: bool) -> list[tuple[str, str]]:
        targets: list[tuple[str, str]] = []
        if analyst and self.settings.analyst_enabled and self.settings.analyst_url:
            targets.append((self.settings.analyst_url, self.settings.analyst_model))
        targets.append((self.settings.primary_url, self.settings.primary_model))
        if self.settings.fallback_url and self.settings.fallback_model:
            targets.append((self.settings.fallback_url, self.settings.fallback_model))
        return targets

    def _build_payload(
        self,
        raw_url: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        analyst: bool = False,
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.analyst_max_tokens if analyst else self.settings.max_tokens,
        }
        if stream:
            payload["stream"] = True
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self.settings.cache_prompt and self.settings.backend in ("auto", "llama_server"):
            payload["cache_prompt"] = True
        if self.settings.backend == "ollama" or (self.settings.backend == "auto" and ":11434" in raw_url):
            payload["options"] = {"num_ctx": self.settings.num_ctx}
        return payload

    async def _run_disposer_calls(
        self,
        tool_calls: list[dict[str, Any]],
        disposer: BrainDisposer,
        caller: Identity,
        *,
        limit: int | None = None,
    ) -> list[tuple[str, str, str]]:
        """Execute LLM-proposed tool calls via BrainDisposer up to `limit` / `disposer.max_calls`."""
        cap = max(1, min(8, limit if limit is not None else disposer.max_calls))
        results: list[tuple[str, str, str]] = []
        for tc in tool_calls[:cap]:
            tc_id = str(tc.get("id") or f"call_{len(results)}")
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "")
            raw_json = str(fn.get("arguments") or "{}")
            try:
                parsed_args = json.loads(raw_json) if raw_json.strip() else {}
            except json.JSONDecodeError:
                parsed_args = {}
            if fn_name == "execute_bot_command":
                cmd_verb = str(parsed_args.get("command") or "")
                cmd_args = str(parsed_args.get("args") or "")
            else:
                cmd_verb = fn_name
                cmd_args = str(parsed_args.get("args") or parsed_args.get("query") or "")
            res = await disposer.dispose_tool_call(cmd_verb, cmd_args, caller)
            results.append((tc_id, fn_name or cmd_verb, res.reply))
        return results

    async def chat(
        self,
        prompt: str,
        *,
        session_key: str,
        context_blocks: list[str] | None = None,
        analyst: bool = False,
        fresh: bool = False,
        disposer: BrainDisposer | None = None,
        caller: Identity | None = None,
        extra_system: str = "",
    ) -> str:
        if not self.settings.enabled:
            return "AI assistant is disabled in settings."
        if fresh:
            self.memory.reset(session_key)

        messages = self._build_messages(
            prompt,
            session_key=session_key,
            context_blocks=context_blocks,
            analyst=analyst,
            extra_system=extra_system,
        )
        use_tools = (
            disposer is not None and caller is not None and self.settings.enable_tool_calling and not analyst
        )
        tools_schema = (disposer.openai_tools(caller) or None) if (use_tools and disposer is not None) else None

        last_err = "No LLM endpoint configured."
        for raw_url, model in self._targets(analyst=analyst):
            base = self._base_v1(raw_url)
            if not base or not model:
                continue
            payload = self._build_payload(raw_url, model, messages, analyst=analyst, tools=tools_schema)
            try:
                res = await self._client.post(f"{base}/chat/completions", headers=self._headers(), json=payload)
                if res.status_code == 400 and tools_schema is not None:
                    # Graceful retry without tools if model template doesn't support tool calling
                    payload = self._build_payload(raw_url, model, messages, analyst=analyst, tools=None)
                    res = await self._client.post(f"{base}/chat/completions", headers=self._headers(), json=payload)
                if res.status_code == 200:
                    data = res.json()
                    choices = data.get("choices") or []
                    if choices:
                        msg = choices[0].get("message") or {}
                        tool_calls = msg.get("tool_calls") or []
                        if tool_calls and disposer is not None and caller is not None and tools_schema is not None:
                            remaining = max(1, min(8, disposer.max_calls))
                            followup_msgs = list(messages)
                            all_tool_replies: list[str] = []
                            cur_msg = msg
                            cur_calls = tool_calls
                            while cur_calls and remaining > 0:
                                executed = await self._run_disposer_calls(
                                    cur_calls, disposer, caller, limit=remaining
                                )
                                remaining -= len(executed)
                                all_tool_replies.extend(r for _, _, r in executed)
                                followup_msgs.append(cur_msg)
                                for tc_id, fn_name, tool_reply in executed:
                                    followup_msgs.append(
                                        {
                                            "role": "tool",
                                            "tool_call_id": tc_id,
                                            "name": fn_name,
                                            "content": tool_reply,
                                        }
                                    )
                                next_tools = tools_schema if remaining > 0 else None
                                f_payload = self._build_payload(
                                    raw_url, model, followup_msgs, analyst=analyst, tools=next_tools
                                )
                                f_res = await self._client.post(
                                    f"{base}/chat/completions", headers=self._headers(), json=f_payload
                                )
                                if f_res.status_code != 200:
                                    break
                                f_choices = f_res.json().get("choices") or []
                                if not f_choices:
                                    break
                                cur_msg = f_choices[0].get("message") or {}
                                cur_calls = (cur_msg.get("tool_calls") or []) if remaining > 0 else []
                                if not cur_calls:
                                    final_text = strip_thinking(str(cur_msg.get("content") or ""))
                                    if final_text:
                                        self.memory.append(session_key, prompt, final_text)
                                        return final_text
                                    break
                            joined_tools = " | ".join(all_tool_replies)
                            self.memory.append(session_key, prompt, joined_tools)
                            return joined_tools

                        content = strip_thinking(str(msg.get("content") or ""))
                        if content:
                            self.memory.append(session_key, prompt, content)
                            return content
                last_err = f"HTTP {res.status_code} from {base}"
            except Exception as exc:
                last_err = str(exc)
                log.warning("LLM target %s (%s) failed: %s", base, model, exc)

        return f"Unable to reach LLM backend ({last_err})."

    async def chat_with_tools(
        self,
        prompt: str,
        *,
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[str]],
        system_prompt: str = "",
        target_url: str = "",
        target_model: str = "",
        require_first_tool: bool = False,
        max_rounds: int = 3,
        max_tokens: int = 2048,
        temperature: float = 0.1,
    ) -> str:
        """Run a multi-round OpenAI tool-calling loop against a dedicated or configured target."""
        if not self.settings.enabled and not target_url.strip():
            return "Unable to reach LLM backend (AI assistant is disabled in settings)."

        messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": prompt})

        targets: list[tuple[str, str]] = []
        if target_url.strip():
            targets.append((target_url.strip(), target_model.strip() or self.settings.primary_model))
        for candidate in self._targets(analyst=False):
            if candidate not in targets:
                targets.append(candidate)

        rounds_cap = max(1, min(8, max_rounds))
        last_err = "No LLM endpoint configured."
        for raw_url, model in targets:
            base = self._base_v1(raw_url)
            if not base or not model:
                continue
            conv_msgs = list(messages)
            failed_target = False
            called_any_tool = False
            for round_idx in range(rounds_cap):
                payload = self._build_payload(raw_url, model, conv_msgs, tools=tools or None)
                payload["max_tokens"] = max_tokens
                payload["temperature"] = temperature
                if tools and round_idx == 0 and require_first_tool:
                    payload["tool_choice"] = "required"
                try:
                    res = await self._client.post(f"{base}/chat/completions", headers=self._headers(), json=payload)
                    if res.status_code == 400 and payload.get("tool_choice") == "required":
                        payload["tool_choice"] = "auto"
                        res = await self._client.post(
                            f"{base}/chat/completions", headers=self._headers(), json=payload
                        )
                    if res.status_code != 200:
                        last_err = f"HTTP {res.status_code} from {base}"
                        failed_target = True
                        break
                    choices = res.json().get("choices") or []
                    if not choices:
                        last_err = f"Empty choices from {base}"
                        failed_target = True
                        break
                    msg = choices[0].get("message") or {}
                    tool_calls = msg.get("tool_calls") or []
                    if tool_calls and tools:
                        called_any_tool = True
                        conv_msgs.append(msg)
                        for idx, tc in enumerate(tool_calls[:8]):
                            tc_id = str(tc.get("id") or f"call_{round_idx}_{idx}")
                            fn = tc.get("function") or {}
                            fn_name = str(fn.get("name") or "")
                            raw_args = fn.get("arguments")
                            if isinstance(raw_args, dict):
                                parsed_args: dict[str, Any] = raw_args
                            else:
                                arg_text = str(raw_args or "{}").strip()
                                try:
                                    loaded = json.loads(arg_text) if arg_text else {}
                                    parsed_args = loaded if isinstance(loaded, dict) else {}
                                except json.JSONDecodeError:
                                    parsed_args = {}
                            tool_output = await tool_executor(fn_name, parsed_args)
                            conv_msgs.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc_id,
                                    "name": fn_name,
                                    "content": tool_output,
                                }
                            )
                        continue
                    if require_first_tool and not called_any_tool:
                        last_err = f"Model at {base} did not invoke a required tool"
                        failed_target = True
                        break
                    content = strip_thinking(str(msg.get("content") or ""))
                    if content:
                        return content
                    last_err = f"Empty response content from {base}"
                    failed_target = True
                    break
                except Exception as exc:
                    last_err = str(exc)
                    log.warning("Tool LLM target %s (%s) failed: %s", base, model, exc)
                    failed_target = True
                    break

            if not failed_target:
                final_payload = self._build_payload(raw_url, model, conv_msgs, tools=None)
                final_payload["max_tokens"] = max_tokens
                final_payload["temperature"] = temperature
                try:
                    f_res = await self._client.post(
                        f"{base}/chat/completions", headers=self._headers(), json=final_payload
                    )
                    if f_res.status_code == 200:
                        f_choices = f_res.json().get("choices") or []
                        if f_choices:
                            final_text = strip_thinking(str((f_choices[0].get("message") or {}).get("content") or ""))
                            if final_text:
                                return final_text
                    last_err = f"Final synthesis returned HTTP {f_res.status_code} from {base}"
                except Exception as exc:
                    last_err = str(exc)
                    log.warning("Tool LLM synthesis %s (%s) failed: %s", base, model, exc)

        return f"Unable to reach LLM backend ({last_err})."

    async def chat_stream(
        self,
        prompt: str,
        *,
        session_key: str,
        context_blocks: list[str] | None = None,
        analyst: bool = False,
        fresh: bool = False,
        disposer: BrainDisposer | None = None,
        caller: Identity | None = None,
    ) -> AsyncIterator[str]:
        """Stream SSE token deltas from `/v1/chat/completions` (`O1`), with tool-call fallback."""
        if not self.settings.enabled:
            yield "AI assistant is disabled in settings."
            return
        if fresh:
            self.memory.reset(session_key)

        messages = self._build_messages(prompt, session_key=session_key, context_blocks=context_blocks, analyst=analyst)
        use_tools = (
            disposer is not None and caller is not None and self.settings.enable_tool_calling and not analyst
        )
        tools_schema = (disposer.openai_tools(caller) or None) if (use_tools and disposer is not None) else None

        last_err = "No LLM endpoint configured."
        for raw_url, model in self._targets(analyst=analyst):
            base = self._base_v1(raw_url)
            if not base or not model:
                continue
            payload = self._build_payload(
                raw_url, model, messages, analyst=analyst, tools=tools_schema, stream=True
            )
            try:
                async with self._client.stream(
                    "POST", f"{base}/chat/completions", headers=self._headers(), json=payload
                ) as res:
                    if res.status_code != 200:
                        last_err = f"HTTP {res.status_code} from {base}"
                        continue
                    collected: list[str] = []
                    tool_accum: dict[int, dict[str, str]] = {}
                    async for line in res.aiter_lines():
                        s = line.strip()
                        if not s or not s.startswith("data:"):
                            continue
                        data_str = s[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        for tc in delta.get("tool_calls") or []:
                            idx = int(tc.get("index", 0))
                            slot = tool_accum.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = str(tc["id"])
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += str(fn["name"])
                            if fn.get("arguments"):
                                slot["arguments"] += str(fn["arguments"])
                        piece = delta.get("content")
                        if isinstance(piece, str) and piece:
                            collected.append(piece)
                            yield piece

                if tool_accum and disposer is not None and caller is not None and tools_schema is not None:
                    remaining = max(1, min(8, disposer.max_calls))
                    followup_msgs = list(messages)
                    all_tool_replies: list[str] = []
                    cur_calls = [
                        {
                            "id": v["id"] or f"call_{k}",
                            "type": "function",
                            "function": {"name": v["name"], "arguments": v["arguments"]},
                        }
                        for k, v in sorted(tool_accum.items())
                    ]
                    cur_assistant_content = "".join(collected)
                    produced_followup_text = False
                    while cur_calls and remaining > 0:
                        executed = await self._run_disposer_calls(
                            cur_calls, disposer, caller, limit=remaining
                        )
                        remaining -= len(executed)
                        all_tool_replies.extend(r for _, _, r in executed)
                        followup_msgs.append(
                            {
                                "role": "assistant",
                                "content": cur_assistant_content,
                                "tool_calls": cur_calls[: len(executed)],
                            }
                        )
                        for tc_id, fn_name, tool_reply in executed:
                            followup_msgs.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc_id,
                                    "name": fn_name,
                                    "content": tool_reply,
                                }
                            )
                        next_tools = tools_schema if remaining > 0 else None
                        f_payload = self._build_payload(
                            raw_url, model, followup_msgs, analyst=analyst, tools=next_tools, stream=True
                        )
                        next_accum: dict[int, dict[str, str]] = {}
                        next_text_parts: list[str] = []
                        async with self._client.stream(
                            "POST", f"{base}/chat/completions", headers=self._headers(), json=f_payload
                        ) as f_res:
                            if f_res.status_code != 200:
                                break
                            async for f_line in f_res.aiter_lines():
                                fs = f_line.strip()
                                if not fs or not fs.startswith("data:"):
                                    continue
                                f_data = fs[5:].strip()
                                if f_data == "[DONE]":
                                    break
                                try:
                                    f_chunk = json.loads(f_data)
                                except json.JSONDecodeError:
                                    continue
                                f_choices = f_chunk.get("choices") or []
                                if not f_choices:
                                    continue
                                f_delta = f_choices[0].get("delta") or {}
                                for tc in f_delta.get("tool_calls") or []:
                                    idx = int(tc.get("index", 0))
                                    slot = next_accum.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                                    if tc.get("id"):
                                        slot["id"] = str(tc["id"])
                                    fn = tc.get("function") or {}
                                    if fn.get("name"):
                                        slot["name"] += str(fn["name"])
                                    if fn.get("arguments"):
                                        slot["arguments"] += str(fn["arguments"])
                                f_piece = f_delta.get("content")
                                if isinstance(f_piece, str) and f_piece:
                                    produced_followup_text = True
                                    next_text_parts.append(f_piece)
                                    collected.append(f_piece)
                                    yield f_piece
                        cur_assistant_content = "".join(next_text_parts)
                        cur_calls = (
                            [
                                {
                                    "id": v["id"] or f"call_{k}",
                                    "type": "function",
                                    "function": {"name": v["name"], "arguments": v["arguments"]},
                                }
                                for k, v in sorted(next_accum.items())
                            ]
                            if (next_accum and remaining > 0)
                            else []
                        )
                    if not produced_followup_text and all_tool_replies:
                        summary = " ".join(all_tool_replies)
                        collected.append(summary)
                        yield summary

                full_text = "".join(collected).strip()
                if full_text:
                    self.memory.append(session_key, prompt, full_text)
                    return
            except Exception as exc:
                last_err = str(exc)
                log.warning("LLM stream target %s (%s) failed: %s", base, model, exc)

        yield f"Unable to reach LLM backend ({last_err})."

    async def vision_extract_json(
        self,
        image_bytes: bytes,
        mime_type: str,
        prompt: str,
    ) -> dict[str, Any] | None:
        """Multimodal vision JSON extraction (`E2` Star Citizen terminal screenshot OCR)."""
        if not self.settings.enabled or not image_bytes:
            return None
        raw_url = self.settings.vision_url or self.settings.primary_url
        model = self.settings.vision_model or self.settings.primary_model
        base = self._base_v1(raw_url)
        if not base or not model:
            return None
        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                ],
            }
        ]
        payload = self._build_payload(raw_url, model, messages, analyst=False)
        payload["temperature"] = 0.0
        try:
            res = await self._client.post(f"{base}/chat/completions", headers=self._headers(), json=payload)
            if res.status_code != 200:
                return None
            choices = res.json().get("choices") or []
            if not choices:
                return None
            raw_content = str(choices[0].get("message", {}).get("content") or "")
            return _extract_json_object(raw_content)
        except Exception as exc:
            log.warning("Vision OCR call failed: %s", exc)
            return None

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
            return {"ok": False, "url": "", "model": self.settings.primary_model}
        try:
            res = await self._client.get(f"{base}/models", headers=self._headers(), timeout=3.0)
            return {"ok": res.status_code == 200, "url": base, "model": self.settings.primary_model}
        except Exception as exc:
            return {"ok": False, "url": base, "model": self.settings.primary_model, "error": str(exc)}

    async def close(self) -> None:
        await self._client.aclose()
