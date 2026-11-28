// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Claim-Check pass for RAG-grounded answers (port of `bot/src/rag/claim-check.ts`).
//! Extracts factual statements from a draft reply, checks lexical grounding against
//! retrieved doctrine chunks, and builds a targeted tightening prompt when claims lack support.

use std::collections::HashSet;

pub const DEFAULT_SUPPORT_THRESHOLD: f64 = 0.35;

#[derive(Debug, Clone)]
pub struct ClaimVerdict {
    pub claim: String,
    pub support: f64,
    pub supported: bool,
}

#[derive(Debug, Clone)]
pub struct ClaimCheckReport {
    pub verdicts: Vec<ClaimVerdict>,
    pub unsupported: Vec<String>,
    pub overall_support: f64,
}

const STOPWORDS: &[&str] = &[
    "that", "this", "with", "from", "have", "were", "been", "they", "them", "their", "there",
    "these", "those", "which", "when", "where", "what", "will", "would", "could", "should",
    "about", "into", "over", "under", "only", "also", "just", "than", "then", "very", "more",
    "most", "some", "such", "each", "other", "after", "before", "being", "does", "done",
    "here", "your", "ours", "must", "shall", "doctrine", "states", "according",
];

fn content_tokens(text: &str) -> HashSet<String> {
    text.split(|c: char| !c.is_alphanumeric() && c != '-' && c != '_')
        .map(|w| w.trim_matches(['-', '_']).to_ascii_lowercase())
        .filter(|w| w.len() >= 4 && !STOPWORDS.contains(&w.as_str()))
        .collect()
}

/// Split a draft reply into candidate factual claims (ignores questions, greetings,
/// code blocks, and trailing `📎 Sources:` footers).
pub fn extract_claims(reply: &str) -> Vec<String> {
    let body = reply
        .split("\n\n📎 Sources:")
        .next()
        .unwrap_or(reply)
        .trim();
    if body.is_empty() {
        return Vec::new();
    }
    let mut claims = Vec::new();
    let mut in_code = false;
    for raw_line in body.lines() {
        let line = raw_line.trim();
        if line.starts_with("```") {
            in_code = !in_code;
            continue;
        }
        if in_code || line.is_empty() || line.starts_with('#') {
            continue;
        }
        let cleaned = line
            .trim_start_matches(['-', '*', '•', ' '])
            .trim();
        for seg in split_sentences(cleaned) {
            let s = seg.trim();
            if s.len() < 24 || s.ends_with('?') {
                continue;
            }
            if content_tokens(s).len() < 3 {
                continue;
            }
            claims.push(s.to_string());
            if claims.len() >= 8 {
                return claims;
            }
        }
    }
    claims
}

fn split_sentences(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let chars: Vec<char> = text.chars().collect();
    for i in 0..chars.len() {
        let c = chars[i];
        cur.push(c);
        let at_end = i + 1 == chars.len();
        let next_space = chars.get(i + 1).is_some_and(|n| n.is_whitespace());
        if (c == '.' || c == '!' || c == '?') && (at_end || next_space) {
            let trimmed = cur.trim();
            if !trimmed.is_empty() {
                out.push(trimmed.to_string());
            }
            cur.clear();
        }
    }
    let rem = cur.trim();
    if !rem.is_empty() {
        out.push(rem.to_string());
    }
    out
}

/// Measure how strongly `claim` is supported by any retrieved source chunk (0.0..=1.0).
pub fn claim_support_score(claim: &str, sources: &[&str]) -> f64 {
    let claim_toks = content_tokens(claim);
    if claim_toks.is_empty() || sources.is_empty() {
        return 0.0;
    }
    let mut combined = HashSet::new();
    let mut best_single = 0.0f64;
    for src in sources {
        let src_toks = content_tokens(src);
        let overlap = claim_toks.iter().filter(|t| src_toks.contains(*t)).count();
        best_single = best_single.max(overlap as f64 / claim_toks.len() as f64);
        combined.extend(src_toks);
    }
    let combined_overlap = claim_toks.iter().filter(|t| combined.contains(*t)).count();
    let combined_score = combined_overlap as f64 / claim_toks.len() as f64;
    best_single.max(combined_score * 0.9)
}

/// Check all extracted factual claims against retrieved sources.
pub fn check_claims(reply: &str, sources: &[&str], threshold: f64) -> ClaimCheckReport {
    let claims = extract_claims(reply);
    if claims.is_empty() {
        return ClaimCheckReport {
            verdicts: Vec::new(),
            unsupported: Vec::new(),
            overall_support: 1.0,
        };
    }
    let mut verdicts = Vec::with_capacity(claims.len());
    let mut unsupported = Vec::new();
    let mut sum = 0.0f64;
    for claim in claims {
        let support = claim_support_score(&claim, sources);
        let supported = support >= threshold;
        sum += support;
        if !supported {
            unsupported.push(claim.clone());
        }
        verdicts.push(ClaimVerdict {
            claim,
            support,
            supported,
        });
    }
    let overall_support = sum / verdicts.len() as f64;
    ClaimCheckReport {
        verdicts,
        unsupported,
        overall_support,
    }
}

/// Prompt asking the LLM to tighten unsupported claims using only verified context.
pub fn build_revision_prompt(
    question: &str,
    draft: &str,
    unsupported: &[String],
    context: &str,
) -> String {
    let flagged = unsupported
        .iter()
        .take(5)
        .map(|c| format!("- {c}"))
        .collect::<Vec<_>>()
        .join("\n");
    format!(
        "Question: {question}\n\n\
         Draft answer:\n{draft}\n\n\
         These statements were not directly supported by the retrieved doctrine:\n{flagged}\n\n\
         Retrieved doctrine context:\n{context}\n\n\
         Revise the draft so every factual claim is grounded in the retrieved doctrine. \
         Drop or clearly qualify any unsupported detail. Keep the Colonel Moneypenny voice and stay concise."
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flags_unsupported_claims_and_accepts_grounded_ones() {
        let sources = &[
            "Heavy fighters establish the outer perimeter before quantum jump. Fuel tenders remain behind the escort screen.",
        ];
        let draft = "Heavy fighters establish the outer perimeter before quantum jump. \
                     Capital destroyers always deploy stealth torpedoes in asteroid belts.\n\n📎 Sources:\n- combat.md";
        let report = check_claims(draft, sources, DEFAULT_SUPPORT_THRESHOLD);
        assert_eq!(report.verdicts.len(), 2);
        assert!(report.verdicts[0].supported);
        assert!(!report.verdicts[1].supported);
        assert_eq!(report.unsupported.len(), 1);
        assert!(report.unsupported[0].contains("stealth torpedoes"));
    }

    #[test]
    fn skips_questions_and_code_blocks() {
        let draft = "```rust\nlet x = 42;\n```\nShould we jump now?";
        assert!(extract_claims(draft).is_empty());
    }
}
