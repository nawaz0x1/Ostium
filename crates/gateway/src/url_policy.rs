//! Outbound upstream URL validation and SSRF guard for the Rust data plane.

use std::net::IpAddr;

use reqwest::Url;
use tokio::net::lookup_host;

const BLOCKED_HOSTS: &[&str] = &[
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
];

fn allow_private_upstreams() -> bool {
    std::env::var("OSTIUM_ALLOW_PRIVATE_UPSTREAMS")
        .map(|v| {
            matches!(
                v.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

fn is_blocked_ip(ip: IpAddr, allow_private: bool) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            if v4.is_unspecified()
                || v4.is_multicast()
                || v4.is_link_local()
                || v4.is_broadcast()
                || v4.octets() == [100, 100, 100, 200]
            {
                return true;
            }
            if !allow_private && (v4.is_loopback() || v4.is_private()) {
                return true;
            }
            false
        }
        IpAddr::V6(v6) => {
            let seg = v6.segments();
            let link_local = (seg[0] & 0xffc0) == 0xfe80;
            let unique_local = (seg[0] & 0xfe00) == 0xfc00;
            let multicast = (seg[0] & 0xff00) == 0xff00;
            if v6.is_unspecified() || multicast || link_local {
                return true;
            }
            if !allow_private && (v6.is_loopback() || unique_local) {
                return true;
            }
            false
        }
    }
}

/// Parses and structurally validates an HTTP(S) upstream URL.
pub fn validate_http_url(raw: &str, label: &str) -> Result<Url, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(format!("{label} is required"));
    }
    if trimmed
        .chars()
        .any(|c| c.is_control() || c.is_whitespace() || matches!(c, '\'' | '"' | '<' | '>' | '\\'))
    {
        return Err(format!("{label} contains invalid characters"));
    }
    let url = Url::parse(trimmed).map_err(|_| format!("{label} is not a valid URL"))?;
    if !matches!(url.scheme(), "http" | "https") {
        return Err(format!("{label} must start with http:// or https://"));
    }
    if !url.username().is_empty() || url.password().is_some() {
        return Err(format!("{label} must not contain embedded credentials"));
    }
    if url.query().is_some() {
        return Err(format!("{label} must not contain a query string"));
    }
    if url.fragment().is_some() {
        return Err(format!("{label} must not contain a fragment"));
    }
    let Some(host) = url.host_str() else {
        return Err(format!("{label} must include a valid host"));
    };
    let host_lower = host.trim_end_matches('.').to_ascii_lowercase();
    if host_lower.is_empty() || BLOCKED_HOSTS.contains(&host_lower.as_str()) {
        return Err(format!("{label} host is not allowed"));
    }
    if let Ok(ip) = host_lower.parse::<IpAddr>()
        && is_blocked_ip(ip, true)
    {
        return Err(format!("{label} points to a disallowed network address"));
    }
    Ok(url)
}

/// Resolves the URL hostname and rejects disallowed network addresses. Loopback/private hosts
/// are rejected unless `OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1` is explicitly set.
pub async fn ensure_upstream_allowed(url: &Url) -> Result<(), String> {
    let Some(host) = url.host_str() else {
        return Err("upstream URL missing host".into());
    };
    let host_lower = host.trim_end_matches('.').to_ascii_lowercase();
    if BLOCKED_HOSTS.contains(&host_lower.as_str()) {
        return Err("upstream host is not allowed".into());
    }
    let allow_private = allow_private_upstreams();
    if let Ok(ip) = host_lower.parse::<IpAddr>() {
        if is_blocked_ip(ip, allow_private) {
            return Err("upstream resolves to a disallowed network address".into());
        }
        return Ok(());
    }
    let port = url
        .port_or_known_default()
        .ok_or_else(|| "upstream URL has no valid port".to_string())?;
    let addrs: Vec<_> = lookup_host((host_lower.as_str(), port))
        .await
        .map_err(|e| format!("could not resolve upstream host: {e}"))?
        .collect();
    if addrs.is_empty() {
        return Err("upstream host did not resolve".into());
    }
    for addr in &addrs {
        if is_blocked_ip(addr.ip(), allow_private) {
            return Err("upstream resolves to a disallowed network address".into());
        }
    }
    Ok(())
}
