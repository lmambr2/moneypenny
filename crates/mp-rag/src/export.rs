// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Pandoc export for doctrine (docx/pdf). Fail-soft if pandoc is missing.

use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExportError {
    InvalidFormat,
    PandocUnavailable,
    Empty,
    PandocFailed,
}

impl ExportError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidFormat => "INVALID_FORMAT",
            Self::PandocUnavailable => "PANDOC_UNAVAILABLE",
            Self::Empty => "EMPTY",
            Self::PandocFailed => "PANDOC_FAILED",
        }
    }

    pub fn status(&self) -> u16 {
        match self {
            Self::InvalidFormat | Self::Empty => 400,
            Self::PandocUnavailable => 503,
            Self::PandocFailed => 502,
        }
    }
}

impl std::fmt::Display for ExportError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::InvalidFormat => "format must be docx or pdf",
            Self::PandocUnavailable => "pandoc is not installed or not on PATH",
            Self::Empty => "document is empty",
            Self::PandocFailed => "pandoc export failed",
        })
    }
}

pub fn is_pandoc_available() -> bool {
    Command::new("pandoc")
        .arg("--version")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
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
        let mut child = Command::new("pandoc")
            .arg("--sandbox")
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
    }
}
