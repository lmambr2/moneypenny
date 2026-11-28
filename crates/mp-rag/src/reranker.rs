// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Optional cross-encoder reranker HTTP client (TEI `/rerank` or OpenAI/Cohere `/v1/rerank`).
//! Fail-open: returns `None` on error/timeout so callers keep ANN vector order.

use std::time::Duration;

use serde_json::{Value, json};

#[derive(Debug, Clone, PartialEq)]
pub struct RerankHit {
    pub index: usize,
    pub score: f64,
}

#[derive(Clone)]
pub struct RerankerClient {
    base_url: String,
    model: String,
    timeout: Duration,
    http: reqwest::Client,
}

impl RerankerClient {
    pub fn new(base_url: impl Into<String>, model: impl Into<String>, timeout_ms: u64) -> Self {
        let base_url = base_url.into().trim().trim_end_matches('/').to_string();
        let m = model.into();
        let model = if m.trim().is_empty() {
            "bge-reranker-large".to_string()
        } else {
            m.trim().to_string()
        };
        let timeout = Duration::from_millis(timeout_ms.clamp(1_000, 120_000));
        let http = reqwest::Client::builder()
            .timeout(timeout)
            .build()
            .expect("reqwest");
        Self {
            base_url,
            model,
            timeout,
            http,
        }
    }

    pub fn from_env() -> Option<Self> {
        let url = std::env::var("RERANKER_URL").ok()?;
        let url = url.trim();
        if url.is_empty() {
            return None;
        }
        let model = std::env::var("RERANKER_MODEL")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "bge-reranker-large".into());
        Some(Self::new(url, model, 30_000))
    }

    pub fn enabled(&self) -> bool {
        !self.base_url.is_empty()
    }

    pub fn model(&self) -> &str {
        &self.model
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    /// Score `query` against `documents`. Returns hits sorted by descending score,
    /// or `None` when disabled or unreachable (fail-open).
    pub async fn rerank(&self, query: &str, documents: &[String]) -> Option<Vec<RerankHit>> {
        if !self.enabled() || query.trim().is_empty() || documents.is_empty() {
            return None;
        }
        let body = json!({
            "model": self.model,
            "query": query,
            "documents": documents,
            "top_n": documents.len(),
        });
        // Primary: TEI / Ollama proxy shape (`POST /rerank`).
        if let Some(hits) = self.post_rerank(&format!("{}/rerank", self.base_url), &body).await {
            return Some(hits);
        }
        // Fallback: OpenAI / Cohere shape (`POST /v1/rerank`).
        let alt_body = json!({
            "model": self.model,
            "query": query,
            "documents": documents,
        });
        if let Some(hits) = self
            .post_rerank(&format!("{}/v1/rerank", self.base_url), &alt_body)
            .await
        {
            return Some(hits);
        }
        tracing::warn!(
            url = %self.base_url,
            model = %self.model,
            "Reranker failed — keeping vector ANN order"
        );
        None
    }

    async fn post_rerank(&self, url: &str, body: &Value) -> Option<Vec<RerankHit>> {
        let res = self
            .http
            .post(url)
            .timeout(self.timeout)
            .json(body)
            .send()
            .await
            .ok()?;
        if !res.status().is_success() {
            return None;
        }
        let data: Value = res.json().await.ok()?;
        parse_rerank_response(&data)
    }
}

pub fn parse_rerank_response(data: &Value) -> Option<Vec<RerankHit>> {
    let arr = data
        .get("results")
        .or_else(|| data.get("data"))
        .and_then(|v| v.as_array())
        .or_else(|| data.as_array())?;
    if arr.is_empty() {
        return None;
    }
    let mut hits: Vec<RerankHit> = arr
        .iter()
        .enumerate()
        .map(|(i, item)| {
            let index = item
                .get("index")
                .and_then(|v| v.as_u64())
                .map(|n| n as usize)
                .unwrap_or(i);
            let score = item
                .get("relevance_score")
                .or_else(|| item.get("score"))
                .and_then(|v| v.as_f64())
                .unwrap_or(0.0);
            RerankHit { index, score }
        })
        .collect();
    hits.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    Some(hits)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_tei_cohere_and_array_shapes() {
        let tei = json!({
            "results": [
                { "index": 0, "relevance_score": 0.12 },
                { "index": 1, "relevance_score": 0.94 }
            ]
        });
        let hits = parse_rerank_response(&tei).unwrap();
        assert_eq!(hits[0].index, 1);
        assert!(hits[0].score > 0.9);

        let raw_arr = json!([
            { "index": 2, "score": 0.8 },
            { "index": 0, "score": 0.3 }
        ]);
        let hits2 = parse_rerank_response(&raw_arr).unwrap();
        assert_eq!(hits2[0].index, 2);
    }

    #[tokio::test]
    async fn fails_open_when_unreachable() {
        let client = RerankerClient::new("http://127.0.0.1:1", "bge-reranker", 1500);
        let docs = vec!["doc a".into(), "doc b".into()];
        assert!(client.rerank("query", &docs).await.is_none());
    }
}
