# Linting & formatting

Moneypenny enforces linting and formatting across both active codebases:

| Layer | Tool | Command |
|-------|------|---------|
| Rust lint (strict) | Clippy | `cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings` |
| Rust tests | Cargo | `cargo test --locked --manifest-path crates/Cargo.toml --workspace` |
| Web format + lint | Biome 2.x | `cd bot/web && npm run lint` |
| Web auto-fix | Biome | `cd bot/web && npm run lint:fix` |
| Web types + bundle | `vue-tsc` + Vite | `cd bot/web && npm run build` |
| Web tests | Vitest | `cd bot/web && npm test` |
| Python sidecars | `py_compile` | `python3 -m py_compile services/*/*.py` |

Web Biome config: [`bot/web/biome.json`](../bot/web/biome.json) (covers `bot/web/src/**`, `vite.config.ts`, `vitest.config.ts`, `package.json`).

---

## Commands

```bash
# Rust workspace
cargo clippy --manifest-path crates/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path crates/Cargo.toml --workspace

# Vue 3 SPA
cd bot/web
npm run lint          # check only (CI)
npm run lint:fix      # apply safe fixes + format + organize imports
npm run format        # format only
npm test              # vitest unit + happy-dom tests
npm run build         # vue-tsc --noEmit && vite build
npm audit --audit-level=moderate
```

---

## Where it runs

| Gate | Checks |
|------|--------|
| `.github/workflows/ci.yml` | Rust `clippy -- -D warnings` + `cargo test --workspace`, Vue `lint` / `test` / `build` / `audit`, Python syntax, shell syntax, English-only guard |
| `scripts/ci-validate.sh` | Same local verification sweep + compose config validation |
| Editor | rust-analyzer + Biome VS Code extension |

---

## Web Biome scope & limits

- **In scope:** `bot/web/src/**`, `vite.config.ts`, `vitest.config.ts`, `package.json`.
- **Out of scope (ignored):** `dist/`, `node_modules/`, SCSS/CSS assets.
- **Vue templates:** Biome formats/lints `<script>` blocks; full template and type checking comes from `vue-tsc --noEmit` in `npm run build`.
- **Style:** single quotes, 2-space indent, trailing commas, `noUnusedImports` error.
- Do **not** run Prettier alongside Biome on the same files.
