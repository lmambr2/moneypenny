// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Policy guard (AGENTS.md): English-only source across `crates/` (excluding
//! vendored upstream crates and `target/`) and `bot/web/src/`. Also decodes
//! `\uXXXX` and `\u{XXXX}` escapes so encoded CJK literals cannot sneak past.

use std::path::{Path, PathBuf};

fn is_cjk(c: char) -> bool {
    let cp = c as u32;
    (0x3400..=0x4DBF).contains(&cp)
        || (0x4E00..=0x9FFF).contains(&cp)
        || (0xF900..=0xFAFF).contains(&cp)
        || (0x3040..=0x30FF).contains(&cp)
        || (0xAC00..=0xD7AF).contains(&cp)
}

fn contains_cjk_or_escaped(src: &str) -> bool {
    if src.chars().any(is_cjk) {
        return true;
    }
    let bytes = src.as_bytes();
    let mut i = 0;
    while i + 5 < bytes.len() {
        if bytes[i] == b'\\' && bytes[i + 1] == b'u' {
            if bytes[i + 2] == b'{' {
                if let Some(close) = bytes[i + 3..].iter().position(|&b| b == b'}') {
                    let hex = &src[i + 3..i + 3 + close];
                    if !hex.is_empty() && hex.len() <= 6
                        && let Ok(cp) = u32::from_str_radix(hex, 16)
                            && char::from_u32(cp).is_some_and(is_cjk) {
                                return true;
                            }
                    i += 3 + close + 1;
                    continue;
                }
            } else if i + 6 <= bytes.len() {
                let hex = &src[i + 2..i + 6];
                if hex.bytes().all(|b| b.is_ascii_hexdigit()) {
                    if let Ok(cp) = u32::from_str_radix(hex, 16)
                        && char::from_u32(cp).is_some_and(is_cjk) {
                            return true;
                        }
                    i += 6;
                    continue;
                }
            }
        }
        i += 1;
    }
    false
}

fn walk_source_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        let name_s = name.to_string_lossy();
        if matches!(
            name_s.as_ref(),
            "target" | "vendor" | "node_modules" | "dist" | ".git"
        ) {
            continue;
        }
        if path.is_dir() {
            walk_source_files(&path, out);
        } else if path.is_file() {
            let ext = path.extension().and_then(|e| e.to_str()).unwrap_or("");
            if matches!(ext, "rs" | "ts" | "vue" | "js" | "mjs" | "json" | "toml" | "sql") {
                out.push(path);
            }
        }
    }
}

#[test]
fn source_tree_is_english_only() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let crates_dir = manifest_dir.parent().expect("crates dir");
    let repo_root = crates_dir.parent().expect("repo root");

    let mut files = Vec::new();
    walk_source_files(crates_dir, &mut files);
    walk_source_files(&repo_root.join("bot/web/src"), &mut files);
    assert!(!files.is_empty(), "expected source files to scan");

    let mut offenders = Vec::new();
    for path in files {
        let Ok(content) = std::fs::read_to_string(&path) else {
            continue;
        };
        if contains_cjk_or_escaped(&content) {
            offenders.push(path.display().to_string());
        }
    }
    assert!(
        offenders.is_empty(),
        "Non-English source detected:\n{}",
        offenders.join("\n")
    );
}

#[test]
fn escape_decoder_catches_hidden_cjk() {
    let js_esc = format!("const s = \"\\{}4e2d\\{}6587\";", "u", "u");
    let rs_esc = format!("let s = \"\\{}{{65e5}}\\{}{{672c}}\";", "u", "u");
    let ok_esc = format!("let s = \"Hello \\{}{{266a}} world\";", "u");
    assert!(contains_cjk_or_escaped(&js_esc));
    assert!(contains_cjk_or_escaped(&rs_esc));
    assert!(!contains_cjk_or_escaped(&ok_esc));
}
