# Releases — Server edition (x86_64 Linux)

Moneypenny ships as a single x86_64 Linux server package containing the Rust bot
workspace (`crates/`), Vue 3 SPA (`bot/web/`), and Python HTTP sidecars (`services/`).

| Artifact | Target |
|----------|--------|
| `moneypenny-server-<ver>.tar.gz` | x86_64 Linux (AMD GPU ROCm/Vulkan preferred; CPU supported) |

The legacy Node bot is archived at git tag `archive/node-bot-final`; see
[docs/rust-rewrite.md](./docs/rust-rewrite.md).

---

## What a release contains

- Rust bot source & multi-stage Dockerfile (`crates/`)
- Vue 3 SPA source (`bot/web/`)
- HTTP sidecars (`services/`)
- Compose base + server overlays (`docker-compose.yml`, `docker-compose.server.yml`, `docker-compose.rootless-fix.yml`)
- Env templates (`.env.example`, `.env.example.server`)
- `install.sh` and operator scripts (`scripts/`)
- Documentation (`DESIGN.md`, `ROADMAP.md`, `docs/*`)

Excluded from packages:

- `crates/target`, `bot/web/node_modules`, `bot/web/dist`
- `bot/data/*` runtime state, `.env` secrets
- Large model weights under `models/`
- Git history

---

## Build packages (maintainer)

From a clean checkout of a release tag:

```bash
./scripts/package-release.sh --version 1.2.0
```

Outputs land in `dist/release/`:

```text
dist/release/moneypenny-server-vX.Y.Z.tar.gz
dist/release/SHA256SUMS
dist/release/MANIFEST-server.txt
```

Validate compose manifests before releasing:

```bash
./scripts/package-release.sh --dry-run
docker compose -f docker-compose.yml -f docker-compose.server.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.server.yml -f docker-compose.rootless-fix.yml config --quiet
```

---

## Install from a release tarball

```bash
tar -xzf moneypenny-server-vX.Y.Z.tar.gz
cd moneypenny-server-vX.Y.Z
./install.sh --with-rag --with-voice -y
# Optional: ollama pull hf.co/unsloth/gemma-4-31B-it-qat-GGUF:UD-Q4_K_XL for !analyst
```

### From git

```bash
git clone https://github.com/lmambr2/moneypenny.git && cd moneypenny
git checkout vX.Y.Z
./install.sh --with-rag --with-voice
```

---

## Default stack

| Service | Profile | Default |
|---------|---------|---------|
| `bot` | `core` | Rust binary + baked Vue 3 SPA (`crates/Dockerfile`) |
| `ollama` | `ollama` | Gemma 4 **12B** QAT (+ embeddings) |
| `turbovec` | `rag` | TurboQuant vector store |
| `stt-whisper` | `voice-server` | `whisper.cpp` (`medium`, Vulkan on AMD / CPU fallback; `large-v3` optional) |
| `piper-tts` | `voice-server` | British English female (`en_GB-cori-medium`) |
| `mempalace-bridge` | `memory` | Semantic memory & KG sidecar |
| `tidal-bridge` / `spotify-bridge` | `stream` (+ `spotify`) | HiFi stream resolvers |

---

## Versioning

- Git tags: `vMAJOR.MINOR.PATCH`
- Breaking compose/env changes are called out in [CHANGELOG.md](./CHANGELOG.md).
- Default branch: `master`.

---

## Smoke checklist (after install)

1. `docker compose ps` — `bot` healthy; selected sidecars up
2. Web UI `http://localhost:3000` — create initial admin account
3. Settings → LLM status reachable
4. `!play` local or YouTube smoke
5. With RAG: upload a `.md`, `!ask` returns `📎 Sources:`
6. With voice: Settings voice on + `textWakeFallback`; speak a skip
7. Optional MCP: set `MCP_ENABLED=1` + long `MCP_TOKEN` in `.env`, recreate bot, point agent client at `http://<host>:3000/mcp` with Bearer token ([docs/mcp-server.md](./docs/mcp-server.md)).
