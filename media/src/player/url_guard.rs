// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! SSRF guard for URLs passed to ffmpeg / yt-dlp.

use std::future::Future;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

const BLOCKED_HOSTNAMES: &[&str] = &[
    "localhost",
    "qdrant",
    "turbovec",
    "ollama",
    "bot",
    "bot-rust",
    "stt-mock",
    "stt-whisper",
    "stt-whisper-cpp",
    "piper-tts",
    "mempalace-bridge",
    "tidal-bridge",
    "spotify-bridge",
    "ace-step",
    "ace-step-adapter",
    "teamspeak",
    "host.docker.internal",
    "metadata.google.internal",
    "metadata",
];

fn parse_ipv4(host: &str) -> Option<[u8; 4]> {
    let mut out = [0u8; 4];
    let parts: Vec<&str> = host.split('.').collect();
    if parts.len() != 4 {
        return None;
    }
    for (i, p) in parts.iter().enumerate() {
        if !p.chars().all(|c| c.is_ascii_digit()) || p.len() > 3 {
            return None;
        }
        let n: u16 = p.parse().ok()?;
        if n > 255 {
            return None;
        }
        out[i] = n as u8;
    }
    Some(out)
}

fn is_private_ipv4(o: [u8; 4]) -> bool {
    let [a, b, ..] = o;
    a == 0
        || a == 10
        || a == 127
        || (a == 169 && b == 254)
        || (a == 172 && (16..=31).contains(&b))
        || (a == 192 && b == 168)
        || (a == 100 && (64..=127).contains(&b))
        || (a == 198 && (b == 18 || b == 19))
        || a >= 224
}

fn ip_blocked(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => is_private_ipv4(v.octets()),
        IpAddr::V6(v) => ipv6_blocked(v),
    }
}

fn ipv6_blocked(v: Ipv6Addr) -> bool {
    if let Some(v4) = v.to_ipv4_mapped() {
        return is_private_ipv4(v4.octets());
    }
    // Deprecated IPv4-compatible (::1.2.3.4) and other embedded v4.
    if let Some(v4) = v.to_ipv4()
        && is_private_ipv4(v4.octets()) {
            return true;
        }
    let segs = v.segments();
    // IPv4-translated (::ffff:0:0/96) and well-known NAT64 (64:ff9b::/96, 64:ff9b:1::/48)
    let embedded_v4 = ((segs[0] == 0 && segs[1] == 0 && segs[2] == 0 && segs[3] == 0 && segs[4] == 0xffff && segs[5] == 0)
        || (segs[0] == 0x0064 && segs[1] == 0xff9b && segs[2] == 0 && segs[3] == 0 && segs[4] == 0 && segs[5] == 0))
        .then(|| {
            [
                (segs[6] >> 8) as u8,
                (segs[6] & 0xff) as u8,
                (segs[7] >> 8) as u8,
                (segs[7] & 0xff) as u8,
            ]
        });
    if let Some(octets) = embedded_v4
        && is_private_ipv4(octets) {
            return true;
        }
    // Local-use NAT64 prefix 64:ff9b:1::/48
    if segs[0] == 0x0064 && segs[1] == 0xff9b && segs[2] == 1 {
        return true;
    }
    v.is_loopback()
        || v.is_unspecified()
        || v.is_multicast()
        || v.is_unique_local()
        || v.is_unicast_link_local()
}

fn host_to_ip(host: &str) -> Option<IpAddr> {
    let h = host.trim_matches(|c| c == '[' || c == ']').trim_end_matches('.');
    if let Ok(ip) = h.parse::<IpAddr>() {
        return Some(ip);
    }
    if let Some(o) = parse_ipv4(h) {
        return Some(IpAddr::V4(Ipv4Addr::new(o[0], o[1], o[2], o[3])));
    }
    // Decimal IPv4 (ffmpeg/curl treat http://2130706433/ as 127.0.0.1).
    if !h.is_empty() && h.chars().all(|c| c.is_ascii_digit())
        && let Ok(n) = h.parse::<u32>() {
            return Some(IpAddr::V4(Ipv4Addr::from(n)));
        }
    None
}

fn env_truthy(key: &str) -> bool {
    std::env::var(key).ok().is_some_and(|v| {
        matches!(
            v.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        )
    })
}

fn is_explicitly_allowed_stream_host(host: &str) -> bool {
    let Ok(raw) = std::env::var("STREAM_ALLOWED_HOSTS") else {
        return false;
    };
    raw.split(',').any(|entry| {
        let e = entry
            .trim()
            .trim_matches(|c| c == '[' || c == ']')
            .trim_end_matches('.')
            .to_ascii_lowercase();
        !e.is_empty() && e == host
    })
}

fn is_lan_rfc1918_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => {
            let [a, b, ..] = v.octets();
            a == 10 || (a == 172 && (16..=31).contains(&b)) || (a == 192 && b == 168)
        }
        IpAddr::V6(v) => v.is_unique_local(),
    }
}

fn ip_blocked_for_playback(ip: IpAddr) -> bool {
    if !ip_blocked(ip) {
        return false;
    }
    if env_truthy("STREAM_ALLOW_LAN") && is_lan_rfc1918_ip(ip) {
        return false;
    }
    true
}

fn host_blocked_literal(host: &str) -> bool {
    let h = host
        .trim_matches(|c| c == '[' || c == ']')
        .trim_end_matches('.')
        .to_ascii_lowercase();
    if h.is_empty() {
        return true;
    }
    if BLOCKED_HOSTNAMES.contains(&h.as_str()) || h.ends_with(".localhost") {
        return true;
    }
    if is_explicitly_allowed_stream_host(&h) {
        return false;
    }
    if let Some(ip) = host_to_ip(&h) {
        return ip_blocked_for_playback(ip);
    }
    false
}

/// Absolute http(s), no userinfo, host is not a private/reserved literal.
pub fn parse_http_host(input: &str) -> Option<(String, String)> {
    let t = input.trim();
    let u = reqwest::Url::parse(t).ok()?;
    if u.scheme() != "http" && u.scheme() != "https" {
        return None;
    }
    if !u.username().is_empty() || u.password().is_some() {
        return None;
    }
    let host = u.host_str()?.trim().to_string();
    if host.is_empty() {
        return None;
    }
    Some((host, t.to_string()))
}

/// Literal-only check (no DNS). http(s) and not a private/reserved host.
pub fn is_public_playback_url(input: &str) -> bool {
    let Some((host, _)) = parse_http_host(input) else {
        return false;
    };
    !host_blocked_literal(&host)
}

/// Returns true when `url` shares exact scheme + host + port with the
/// operator-configured `LIBRESPOT_HTTP_BASE` (so self-hosted Spotify bridge
/// audio can stream from internal librespot without relaxing global SSRF).
pub fn is_configured_librespot_url(url: &str) -> bool {
    let Ok(base) = std::env::var("LIBRESPOT_HTTP_BASE") else {
        return false;
    };
    let base = base.trim();
    if base.is_empty() {
        return false;
    }
    let (Ok(b), Ok(u)) = (reqwest::Url::parse(base), reqwest::Url::parse(url.trim())) else {
        return false;
    };
    if !matches!(u.scheme(), "http" | "https") || !u.username().is_empty() || u.password().is_some() {
        return false;
    }
    b.scheme() == u.scheme()
        && b.host_str() == u.host_str()
        && b.port_or_known_default() == u.port_or_known_default()
}

/// Async DNS-checked SSRF guard with a 1500 ms lookup timeout.
pub async fn assert_public_playback_url_async(input: &str) -> bool {
    if !is_public_playback_url(input) {
        return false;
    }
    let Some((host, _)) = parse_http_host(input) else {
        return false;
    };
    let h = host
        .trim_matches(|c| c == '[' || c == ']')
        .trim_end_matches('.')
        .to_ascii_lowercase();
    if is_explicitly_allowed_stream_host(&h) || host_to_ip(&host).is_some() {
        return true;
    }
    let target = format!("{host}:443");
    let res = tokio::time::timeout(
        std::time::Duration::from_millis(1500),
        tokio::net::lookup_host(target),
    )
    .await;
    let Ok(Ok(addrs)) = res else {
        return false;
    };
    let mut any = false;
    for a in addrs {
        any = true;
        if ip_blocked_for_playback(a.ip()) {
            return false;
        }
    }
    any
}

async fn resolve_safe_playback_url_with<F, Fut>(
    input: &str,
    mut validate: F,
) -> Option<String>
where
    F: FnMut(&str) -> Fut,
    Fut: Future<Output = bool>,
{
    let mut current = input.trim().to_string();
    if !validate(&current).await {
        return None;
    }
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(std::time::Duration::from_secs(4))
        .build()
        .ok()?;
    for _ in 0..5 {
        let res = client
            .get(&current)
            .header(reqwest::header::RANGE, "bytes=0-0")
            .send()
            .await
            .ok()?;
        if res.status().is_redirection() {
            let loc = res
                .headers()
                .get(reqwest::header::LOCATION)
                .and_then(|v| v.to_str().ok())?;
            let base = reqwest::Url::parse(&current).ok()?;
            let next = base.join(loc).ok()?.to_string();
            if !assert_public_playback_url_async(&next).await {
                return None;
            }
            current = next;
        } else {
            return Some(current);
        }
    }
    // Too many redirects — fail closed.
    None
}

/// Follow up to 5 HTTP redirects manually, validating every hop against the
/// SSRF guard and failing closed on network/HTTP errors so ffmpeg cannot be
/// bounced via 302 to internal services.
pub async fn resolve_safe_playback_url_async(input: &str) -> Option<String> {
    resolve_safe_playback_url_with(input, |u| {
        let owned = u.to_string();
        async move { assert_public_playback_url_async(&owned).await }
    })
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_loopback_and_file() {
        assert!(!is_public_playback_url("http://127.0.0.1/x"));
        assert!(!is_public_playback_url("http://localhost/x"));
        assert!(!is_public_playback_url("file:///etc/passwd"));
        assert!(!is_public_playback_url("ftp://youtube.com/x"));
        assert!(!is_public_playback_url("http://192.168.1.1/x"));
        assert!(!is_public_playback_url("http://piper-tts/v1"));
    }

    #[test]
    fn allows_public_https() {
        assert!(is_public_playback_url("https://example.com/a.mp3"));
        assert!(is_public_playback_url(
            "https://www.youtube.com/watch?v=hLOheGDwD_0"
        ));
    }

    #[test]
    fn rejects_userinfo_and_at_tricks() {
        assert!(!is_public_playback_url(
            "https://www.youtube.com:443@127.0.0.1/watch?v=x"
        ));
        assert!(!is_public_playback_url("http://user:pass@example.com/x"));
        assert!(!is_public_playback_url("http://127.0.0.1@example.com/x"));
        assert!(!is_public_playback_url("http://user@127.0.0.1/x"));
    }

    #[tokio::test]
    async fn rejects_mapped_ipv6_and_unspecified() {
        assert!(!is_public_playback_url("http://[::ffff:127.0.0.1]/x"));
        assert!(!is_public_playback_url("http://[::ffff:169.254.169.254]/"));
        assert!(!is_public_playback_url("http://[::1]/x"));
        assert!(!is_public_playback_url("http://[::]/x"));
        assert!(!is_public_playback_url("http://[fc00::1]/x"));
        assert!(!is_public_playback_url("http://[fe80::1]/x"));
        assert!(
            !assert_public_playback_url_async("http://[::ffff:127.0.0.1]/a.mp3").await
        );
        assert!(
            !assert_public_playback_url_async("http://[::ffff:169.254.169.254]/").await
        );
    }

    #[test]
    fn rejects_decimal_ipv4() {
        // 127.0.0.1
        assert!(!is_public_playback_url("http://2130706433/x"));
    }

    #[tokio::test]
    async fn redirect_resolver_rejects_private_targets_and_fails_closed() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                tokio::spawn(async move {
                    let mut buf = [0u8; 1024];
                    let n = sock.read(&mut buf).await.unwrap_or(0);
                    let req = String::from_utf8_lossy(&buf[..n]);
                    let path = req
                        .lines()
                        .next()
                        .and_then(|l| l.split_whitespace().nth(1))
                        .unwrap_or("/");
                    match path {
                        "/redir-loopback" => {
                            let resp = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:11434/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                            let _ = sock.write_all(resp.as_bytes()).await;
                        }
                        "/redir-metadata" => {
                            let resp = "HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                            let _ = sock.write_all(resp.as_bytes()).await;
                        }
                        "/reset" => {
                            drop(sock);
                        }
                        _ => {
                            let resp = "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok";
                            let _ = sock.write_all(resp.as_bytes()).await;
                        }
                    }
                });
            }
        });

        let base = format!("http://{addr}");
        let allow_initial = |u: &str| {
            let ok = u.starts_with(&base);
            async move { ok }
        };

        assert!(
            resolve_safe_playback_url_with(&format!("{base}/redir-loopback"), allow_initial)
                .await
                .is_none()
        );
        assert!(
            resolve_safe_playback_url_with(&format!("{base}/redir-metadata"), allow_initial)
                .await
                .is_none()
        );
        assert!(
            resolve_safe_playback_url_with(&format!("{base}/reset"), allow_initial)
                .await
                .is_none()
        );
        assert_eq!(
            resolve_safe_playback_url_with(&format!("{base}/ok"), allow_initial).await,
            Some(format!("{base}/ok"))
        );
    }
}
