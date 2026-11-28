#!/usr/bin/env node
/**
 * Light RAG / org-memory eval (R3) — calls admin API or runs Rust unit fixtures.
 *
 *   node scripts/rag-eval.mjs --fixtures   # offline unit path via cargo test
 *   node scripts/rag-eval.mjs --url http://127.0.0.1:3000 --cookie 'moneypenny_session=…'
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const args = process.argv.slice(2);

if (args.includes("--fixtures") || args.length === 0) {
  console.log("Running mp-rag eval unit fixtures…");
  const r = spawnSync(
    "cargo",
    ["test", "--manifest-path", join(root, "crates/Cargo.toml"), "-p", "mp-rag", "eval::tests"],
    { cwd: root, stdio: "inherit" },
  );
  process.exit(r.status ?? 1);
}

const urlIdx = args.indexOf("--url");
const cookieIdx = args.indexOf("--cookie");
const base = urlIdx >= 0 ? args[urlIdx + 1] : "http://127.0.0.1:3000";
const cookie = cookieIdx >= 0 ? args[cookieIdx + 1] : "";

const res = await fetch(`${base.replace(/\/$/, "")}/api/bot/rag/eval`, {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    Origin: base.replace(/\/$/, ""),
    ...(cookie ? { Cookie: cookie } : {}),
  },
  body: "{}",
});
const data = await res.json();
console.log(JSON.stringify(data, null, 2));
process.exit(data.ok ? 0 : 1);
