# Remote & Split-Brain LLM Configuration

Point **chat / tool-calling / roast grading** at a local or LAN Ollama host while
optionally keeping **embeddings + TurboVec** on the bot host (`llmUrl` vs `embeddingUrl`
in Settings → AI & Permissions), plus optional fallback and 31B analyst delegation.

---

## Workstation / Server Ollama prep

**Requires Ollama ≥ 0.30** (Gemma 4 `gemma4` architecture).

1. Install [Ollama](https://ollama.com) and pull a tool-capable model:

   ```bash
   ollama pull hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL
   ```

2. Confirm Ollama is reachable:

   ```bash
   ss -tlnp | grep 11434
   curl http://127.0.0.1:11434/api/tags
   ```

3. **Firewall (when Ollama is on another LAN host):** allow TCP `11434` only from the bot server's IP:

   ```bash
   sudo ufw allow from 192.168.x.x to any port 11434 proto tcp
   ```

4. Verify tool-calling (required for natural-language music control):

   ```bash
   curl http://127.0.0.1:11434/v1/chat/completions -d '{
     "model":"hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL",
     "messages":[{"role":"user","content":"play jazz"}],
     "tools":[{"type":"function","function":{"name":"play_music","description":"Play","parameters":{"type":"object","properties":{"query":{"type":"string"}},"required":["query"]}}}],
     "tool_choice":"auto"
   }'
   ```

---

## Bot configuration

In **Settings → AI & Permissions** (or `bot/data/config.json`):

```json
{
  "llmEnabled": true,
  "llmUrl": "http://192.168.x.x:11434",
  "llmModel": "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL",
  "llmFallbackUrl": "http://ollama:11434",
  "llmFallbackModel": "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL",
  "embeddingUrl": "http://ollama:11434",
  "embeddingModel": "bge-large-en-v1.5",
  "ragEnabled": true
}
```

Or pass it at install time:

```bash
./install.sh --with-rag --with-voice \
  --llm http://192.168.x.x:11434 \
  --model hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL
```

Test connectivity from the bot container:

```bash
docker exec moneypenny-bot-1 curl -fsS http://192.168.x.x:11434/api/tags
```

Save settings (hot-reloads) and verify **LLM status** in Settings, then test `!ask` in TeamSpeak.

---

## Analyst delegation — **opt-in 31B**

| Role | Typical host | Model | Default |
|------|--------------|-------|---------|
| Fast chat / tools | Server / LAN | Gemma 4 **12B** QAT | **On** |
| Analyst delegate | Same host (or second GPU box) | Gemma 4 **31B** QAT | **Off** |
| Embeddings | Bot host / Ollama | `bge-large-en-v1.5` | as configured |

**Do not leave 12B and 31B both resident unless VRAM can hold them:**

| VRAM (ballpark, Q4) | Policy |
|---------------------|--------|
| **< ~20 GB** | 12B only. Do not enable analyst 31B (or use a second machine). |
| **~20–24 GB** | Enable 31B only if you accept Ollama swapping (`OLLAMA_MAX_LOADED_MODELS=1`). |
| **≥ ~28–32 GB** | Safe to keep both resident if desired. |

In the web UI: **Settings → AI → "Enable heavy analyst model (31B)"** (off by default).
That toggle writes `llmDelegateUrl` / `llmDelegateModel`.

```json
{
  "llmDelegateUrl": "http://192.168.x.x:11434",
  "llmDelegateModel": "hf.co/unsloth/gemma-4-31B-it-qat-GGUF:UD-Q4_K_XL"
}
```

Pull 31B only after enabling the toggle:

```bash
ollama pull hf.co/unsloth/gemma-4-31B-it-qat-GGUF:UD-Q4_K_XL
```

Users invoke via `!analyst <task>` / `!agent <task>`, or the fast model can propose
the `delegate_to_agent` tool. RAG context is injected on the delegate path the same way as `!ask`.
Only server-groups granted `@analyst` (admins by default) may invoke delegate tools.

---

## Fallback behavior

When `llmFallbackUrl` / `llmFallbackModel` are configured, transient failures or timeouts on
the primary endpoint automatically fall back once to the secondary endpoint. Check primary vs.
fallback reachability in Settings → **Check**.

---

## Security notes

- Ollama has **no built-in auth**. Bind to localhost or a trusted LAN only; do not port-forward `:11434` to the public internet.
- The Moneypenny web UI stays localhost-only by default (DESIGN §11).