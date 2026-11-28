// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Pandoc export for doctrine (docx/pdf). Fail-soft if pandoc is missing.

use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExportError {
    InvalidFormat,
    PandocUnavailable,
    PdfEngineUnavailable,
    Empty,
    PandocFailed,
}

impl ExportError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidFormat => "INVALID_FORMAT",
            Self::PandocUnavailable => "PANDOC_UNAVAILABLE",
            Self::PdfEngineUnavailable => "PDF_ENGINE_UNAVAILABLE",
            Self::Empty => "EMPTY",
            Self::PandocFailed => "PANDOC_FAILED",
        }
    }

    pub fn status(&self) -> u16 {
        match self {
            Self::InvalidFormat | Self::Empty => 400,
            Self::PandocUnavailable | Self::PdfEngineUnavailable => 503,
            Self::PandocFailed => 502,
        }
    }
}

impl std::fmt::Display for ExportError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::InvalidFormat => "format must be docx or pdf",
            Self::PandocUnavailable => "pandoc is not installed or not on PATH",
            Self::PdfEngineUnavailable => {
                "no PDF engine (typst, weasyprint, xelatex, pdflatex) is installed on PATH"
            }
            Self::Empty => "document is empty",
            Self::PandocFailed => "pandoc export failed",
        })
    }
}

fn binary_available(bin: &str, flag: &str) -> bool {
    Command::new(bin)
        .arg(flag)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

pub fn is_pandoc_available() -> bool {
    binary_available("pandoc", "--version")
}

/// Parse `pandoc X.Y[.Z]` version tuple from `pandoc --version` stdout.
pub fn parse_pandoc_version(stdout: &str) -> Option<(u32, u32, u32)> {
    let first = stdout.lines().next()?;
    let ver = first
        .split_whitespace()
        .find(|tok| tok.chars().next().is_some_and(|c| c.is_ascii_digit()))?;
    let mut parts = ver.split('.');
    let major = parts.next()?.parse::<u32>().ok()?;
    let minor = parts.next().and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
    let patch = parts
        .next()
        .and_then(|s| {
            let digits: String = s.chars().take_while(|c| c.is_ascii_digit()).collect();
            digits.parse::<u32>().ok()
        })
        .unwrap_or(0);
    Some((major, minor, patch))
}

/// Pandoc added `--pdf-engine=typst` in 3.1.2.
pub fn pandoc_supports_typst() -> bool {
    let Ok(out) = Command::new("pandoc").arg("--version").output() else {
        return false;
    };
    if !out.status.success() {
        return false;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    parse_pandoc_version(&text).is_some_and(|v| v >= (3, 1, 2))
}

/// Auto-detect the best available PDF engine for Pandoc.
/// Priority: `typst` (if Pandoc >= 3.1.2) → `weasyprint` → `xelatex` → `pdflatex`.
pub fn detect_pdf_engine() -> Option<&'static str> {
    if pandoc_supports_typst() && binary_available("typst", "--version") {
        return Some("typst");
    }
    if binary_available("weasyprint", "--version") {
        return Some("weasyprint");
    }
    if binary_available("xelatex", "--version") {
        return Some("xelatex");
    }
    if binary_available("pdflatex", "--version") {
        return Some("pdflatex");
    }
    None
}

pub fn prepare_markdown_for_export(markdown: &str) -> String {
    let marker = "\n\n📎 Sources:";
    let cut = markdown.find(marker).unwrap_or(markdown.len());
    markdown[..cut].trim().to_string()
}

pub fn export_filename(source: &str, format: &str) -> String {
    let posix = source.replace('\\', "/");
    let file = posix.rsplit('/').next().unwrap_or("document");
    let base = file.trim_end_matches(".markdown").trim_end_matches(".md");
    let ext = if format == "pdf" { "pdf" } else { "docx" };
    format!("{base}.{ext}")
}

pub fn export_content_type(format: &str) -> &'static str {
    if format == "pdf" {
        "application/pdf"
    } else {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    }
}

pub fn export_markdown(markdown: &str, format: &str) -> Result<Vec<u8>, ExportError> {
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    if format != "docx" && format != "pdf" {
        return Err(ExportError::InvalidFormat);
    }
    if !is_pandoc_available() {
        return Err(ExportError::PandocUnavailable);
    }
    let pdf_engine = if format == "pdf" {
        Some(detect_pdf_engine().ok_or(ExportError::PdfEngineUnavailable)?)
    } else {
        None
    };
    let body = prepare_markdown_for_export(markdown);
    if body.is_empty() {
        return Err(ExportError::Empty);
    }
    let n = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!(
        "moneypenny-export-{}-{n}-{seq}",
        std::process::id()
    ));
    let _ = std::fs::create_dir_all(&dir);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700));
    }
    let input = dir.join("input.md");
    let ext = if format == "pdf" { "pdf" } else { "docx" };
    let output = dir.join(format!("output.{ext}"));
    let write = (|| {
        std::fs::write(&input, body.as_bytes()).map_err(|_| ExportError::PandocFailed)?;
        let mut cmd = Command::new("pandoc");
        cmd.arg("--sandbox");
        if let Some(engine) = pdf_engine {
            cmd.arg(format!("--pdf-engine={engine}"));
            if engine == "typst" {
                // Keep Typst file reads confined to the isolated temp directory.
                cmd.arg(format!("--pdf-engine-opt=--root={}", dir.display()));
            }
        }
        let mut child = cmd
            .arg(&input)
            .arg("-o")
            .arg(&output)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .map_err(|_| ExportError::PandocFailed)?;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
        let st = loop {
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    if std::time::Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        return Err(ExportError::PandocFailed);
                    }
                    std::thread::sleep(std::time::Duration::from_millis(25));
                }
                Err(_) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(ExportError::PandocFailed);
                }
            }
        };
        if !st.success() {
            return Err(ExportError::PandocFailed);
        }
        std::fs::read(&output).map_err(|_| ExportError::PandocFailed)
    })();
    let _ = std::fs::remove_dir_all(&dir);
    write
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_sources_footer() {
        let s = prepare_markdown_for_export("Hello\n\n📎 Sources:\n- a");
        assert_eq!(s, "Hello");
    }

    #[test]
    fn filename_from_source() {
        assert_eq!(export_filename("ops/combat.md", "docx"), "combat.docx");
        assert_eq!(export_filename("ops/combat.md", "pdf"), "combat.pdf");
    }

    #[test]
    fn parses_pandoc_versions() {
        assert_eq!(parse_pandoc_version("pandoc 3.14\nFeatures: +server"), Some((3, 14, 0)));
        assert_eq!(parse_pandoc_version("pandoc 3.1.2\n"), Some((3, 1, 2)));
        assert_eq!(parse_pandoc_version("pandoc 2.17.1.1\n"), Some((2, 17, 1)));
        assert_eq!(parse_pandoc_version("not pandoc"), None);
    }

    #[test]
    fn pdf_engine_unavailable_error_metadata() {
        assert_eq!(ExportError::PdfEngineUnavailable.code(), "PDF_ENGINE_UNAVAILABLE");
        assert_eq!(ExportError::PdfEngineUnavailable.status(), 503);
    }
}
