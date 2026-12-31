//! Server-rendered Brutalist HTML pages for Ostium (`/` landing, `/app` user dashboard,
//! and `/admin` control room with automatic provider price sync + percentage markup UI).
//!
//! Zero external JS frameworks or tracking scripts — uses clean semantic HTML + small vanilla JS
//! that talks to the `/auth/*`, `/api/*`, and `/admin/api/*` endpoints with automatic `X-CSRF-Token`
//! forwarding from the `ostium_csrf` cookie.

use ostium_core::catalog::PublicModelObject;
use ostium_core::pricing::TokenRates;
use ostium_core::{format_bps_as_percent, format_nano_usd, format_rate_per_million};
use ostium_store::models::{
    AdminOverviewStats, ApiKeyMeta, ProviderModelRecord, ProviderRecord, PublicModelAdminView,
    UsageEventRecord, UserRecord, WalletRecord,
};

fn escape_html(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(c),
        }
    }
    out
}

const BRUTALIST_CSS: &str = r#"
:root {
  --bg: #f6f3e8;
  --surface: #ffffff;
  --ink: #111111;
  --muted: #555555;
  --accent: #ffe600;
  --danger: #ff3b30;
  --ok: #0a8754;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  background: var(--bg); color: var(--ink); line-height: 1.45;
}
.wrap { max-width: 1180px; margin: 0 auto; }
header.bar {
  display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px;
  background: var(--accent); border: 3px solid var(--ink); padding: 14px 18px;
  box-shadow: 5px 5px 0 var(--ink); margin-bottom: 24px;
}
h1, h2, h3 { margin: 0 0 12px 0; text-transform: uppercase; letter-spacing: 0.03em; }
.card {
  background: var(--surface); border: 3px solid var(--ink); padding: 16px;
  box-shadow: 4px 4px 0 var(--ink); margin-bottom: 20px;
}
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin-bottom: 20px; }
.stat { font-size: 1.5rem; font-weight: 800; margin-top: 6px; }
table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
th, td { border: 2px solid var(--ink); padding: 8px 10px; text-align: left; vertical-align: top; }
th { background: var(--accent); text-transform: uppercase; }
input, select, button {
  font-family: inherit; font-size: 0.9rem; border: 2px solid var(--ink); padding: 7px 10px;
}
button, .btn {
  background: var(--accent); color: var(--ink); font-weight: 700; cursor: pointer;
  text-decoration: none; display: inline-block; box-shadow: 2px 2px 0 var(--ink);
}
button:hover, .btn:hover { transform: translate(-1px, -1px); box-shadow: 3px 3px 0 var(--ink); }
.badge { display: inline-block; padding: 2px 6px; border: 1.5px solid var(--ink); font-size: 0.75rem; font-weight: 700; }
.badge-auto { background: #c3f7d6; }
.badge-warn { background: #ffd2cc; color: #7a0b00; }
.row-form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; }
pre.notice { background: #111; color: #ffe600; padding: 12px; border: 2px solid var(--ink); overflow-x: auto; }
"#;

const CLIENT_HELPER_JS: &str = r#"
function getCsrf() {
  const m = document.cookie.match(/(?:^|;\s*)ostium_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '';
}
async function apiPost(url, payload, method = 'POST') {
  const res = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': getCsrf() },
    body: payload ? JSON.stringify(payload) : '{}'
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    alert('Error (' + res.status + '): ' + (data.error || JSON.stringify(data)));
    return null;
  }
  return data;
}
"#;

pub fn render_landing_page(
    models: &[PublicModelObject],
    current_user: Option<&UserRecord>,
) -> String {
    let mut rows = String::new();
    for m in models {
        let cache_read = m
            .pricing_per_million
            .input_cache_read
            .as_deref()
            .unwrap_or("—");
        rows.push_str(&format!(
            "<tr><td><code>{}</code></td><td>{}</td><td>${}</td><td>${}</td><td>{}</td><td>{}</td></tr>",
            escape_html(&m.id),
            escape_html(&m.name),
            escape_html(&m.pricing_per_million.prompt),
            escape_html(&m.pricing_per_million.completion),
            if cache_read == "—" { "—".into() } else { format!("${}", escape_html(cache_read)) },
            m.context_length.map(|c| c.to_string()).unwrap_or_else(|| "—".into()),
        ));
    }
    if rows.is_empty() {
        rows.push_str("<tr><td colspan=\"6\">No public models enabled yet. Sign in as admin to add providers &amp; models.</td></tr>");
    }

    let nav = match current_user {
        Some(u) => format!(
            "<span>Signed in as <b>{}</b> ({})</span> <a class=\"btn\" href=\"/app\">Dashboard</a>{}",
            escape_html(&u.email),
            u.role.as_str(),
            if u.role.is_staff() {
                " <a class=\"btn\" href=\"/admin\">Admin</a>"
            } else {
                ""
            }
        ),
        None => "<a class=\"btn\" href=\"#auth\">Sign In / Sign Up</a>".to_string(),
    };

    format!(
        r#"<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Ostium — LLM API Gateway</title><style>{BRUTALIST_CSS}</style></head>
<body><div class="wrap">
  <header class="bar">
    <div><h1>OSTIUM</h1><div>Drop-in OpenAI &amp; Anthropic LLM API Gateway · Exact Token Billing</div></div>
    <div>{nav}</div>
  </header>

  <div class="card">
    <h2>Model Catalog &amp; Pricing (USD per 1M tokens)</h2>
    <p>Machine-readable RedPill-compatible catalog available at <code>GET /v1/models</code> on the gateway.</p>
    <table>
      <thead><tr><th>Model Slug</th><th>Name</th><th>Input / 1M</th><th>Output / 1M</th><th>Cached Input / 1M</th><th>Context</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>

  <div class="card" id="auth">
    <h2>Sign In or Create Account</h2>
    <div class="row-form">
      <input id="email" type="email" placeholder="you@example.com">
      <input id="pw" type="password" placeholder="Password (min 8 chars)">
      <button onclick="doAuth('/auth/login')">Sign In</button>
      <button onclick="doAuth('/auth/signup')">Create Account</button>
    </div>
  </div>
</div>
<script>{CLIENT_HELPER_JS}
async function doAuth(path) {{
  const email = document.getElementById('email').value;
  const password = document.getElementById('pw').value;
  const res = await fetch(path, {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{ email, password }})
  }});
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) {{ alert(data.error || 'Authentication failed'); return; }}
  window.location.href = '/app';
}}
</script></body></html>"#
    )
}

pub fn render_user_dashboard(
    user: &UserRecord,
    wallet: &WalletRecord,
    keys: &[ApiKeyMeta],
    usage: &[UsageEventRecord],
) -> String {
    let total_tokens: i64 = usage.iter().map(|u| u.total_tokens).sum();
    let cached_tokens: i64 = usage.iter().map(|u| u.cached_input_tokens).sum();

    let mut key_rows = String::new();
    for k in keys {
        let status = if k.revoked_at.is_some() {
            "REVOKED"
        } else if k.enabled {
            "ACTIVE"
        } else {
            "DISABLED"
        };
        key_rows.push_str(&format!(
            "<tr><td>{}</td><td><code>{}••••</code></td><td>{}</td><td>${}</td><td>{}</td></tr>",
            escape_html(&k.name),
            escape_html(&k.key_prefix),
            status,
            format_nano_usd(k.spent_nano),
            if k.revoked_at.is_none() {
                format!("<button onclick=\"revokeKey({})\">Revoke</button>", k.id)
            } else {
                "—".into()
            }
        ));
    }
    if key_rows.is_empty() {
        key_rows.push_str("<tr><td colspan=\"5\">No API keys yet. Create one below.</td></tr>");
    }

    let mut usage_rows = String::new();
    for u in usage {
        usage_rows.push_str(&format!(
            "<tr><td><code>{}</code></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>${}{}</td><td>{} ms</td><td>{}</td></tr>",
            escape_html(&u.model_slug),
            u.status_code,
            u.input_tokens,
            u.cached_input_tokens,
            u.output_tokens,
            format_nano_usd(u.charge_nano),
            if u.shadow_billed { " (shadow)" } else { "" },
            u.latency_ms.unwrap_or(0),
            escape_html(u.affinity_status.as_deref().unwrap_or("—")),
        ));
    }
    if usage_rows.is_empty() {
        usage_rows.push_str("<tr><td colspan=\"8\">No API requests recorded yet.</td></tr>");
    }

    let admin_link = if user.role.is_staff() {
        "<a class=\"btn\" href=\"/admin\">Admin Console</a> "
    } else {
        ""
    };

    format!(
        r#"<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Dashboard — Ostium</title><style>{BRUTALIST_CSS}</style></head>
<body><div class="wrap">
  <header class="bar">
    <div><h1>OSTIUM DASHBOARD</h1><div>Account: <b>{email}</b> · Role: <code>{role}</code></div></div>
    <div>{admin_link}<a class="btn" href="/">Catalog</a> <button onclick="logout()">Sign Out</button></div>
  </header>

  <div class="grid">
    <div class="card"><div>Available Balance</div><div class="stat">${avail}</div></div>
    <div class="card"><div>Lifetime Spend</div><div class="stat">${spent}</div></div>
    <div class="card"><div>Recent Tokens</div><div class="stat">{total_tokens}</div></div>
    <div class="card"><div>Cached Input Tokens</div><div class="stat">{cached_tokens}</div></div>
  </div>

  <div class="card">
    <h2>API Keys</h2>
    <div id="newKeyBox" style="display:none"><pre class="notice" id="newKeyVal"></pre></div>
    <div class="row-form" style="margin-bottom:12px">
      <input id="keyName" placeholder="Key name (e.g. Claude Code)">
      <button onclick="createKey()">+ Create API Key</button>
    </div>
    <table>
      <thead><tr><th>Name</th><th>Prefix</th><th>Status</th><th>Spend</th><th>Action</th></tr></thead>
      <tbody>{key_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Recent Requests</h2>
    <table>
      <thead><tr><th>Model</th><th>HTTP</th><th>Input</th><th>Cached</th><th>Output</th><th>Charge</th><th>Latency</th><th>Affinity</th></tr></thead>
      <tbody>{usage_rows}</tbody>
    </table>
  </div>
</div>
<script>{CLIENT_HELPER_JS}
async function createKey() {{
  const name = document.getElementById('keyName').value || 'Default Key';
  const data = await apiPost('/api/keys', {{ name }});
  if (data && data.secret) {{
    document.getElementById('newKeyBox').style.display = 'block';
    document.getElementById('newKeyVal').textContent = 'SAVE THIS KEY NOW (shown once): ' + data.secret;
  }}
}}
async function revokeKey(id) {{
  if (await apiPost('/api/keys/' + id, {{}}, 'DELETE')) location.reload();
}}
async function logout() {{
  await apiPost('/auth/logout', {{}});
  location.href = '/';
}}
</script></body></html>"#,
        email = escape_html(&user.email),
        role = user.role.as_str(),
        avail = format_nano_usd(wallet.available_nano),
        spent = format_nano_usd(wallet.lifetime_spent_nano),
    )
}

#[allow(clippy::too_many_arguments)]
pub fn render_admin_console(
    staff: &UserRecord,
    overview: &AdminOverviewStats,
    providers: &[ProviderRecord],
    models: &[PublicModelAdminView],
    provider_models: &[ProviderModelRecord],
    auto_sync_enabled: bool,
    auto_sync_interval_sec: u64,
    default_markup_bps: i64,
    default_fixed_nano: &TokenRates,
) -> String {
    let default_markup_pct = format_bps_as_percent(default_markup_bps);
    let def_fix_in = format_rate_per_million(default_fixed_nano.input_nano);
    let def_fix_out = format_rate_per_million(default_fixed_nano.output_nano);
    let def_fix_cache = format_rate_per_million(default_fixed_nano.cached_input_nano);

    let mut prov_rows = String::new();
    for p in providers {
        prov_rows.push_str(&format!(
            "<tr><td>{}</td><td><code>{}</code></td><td><code>{}</code></td><td>{}</td><td><button onclick=\"syncProvider({})\">Sync /models &amp; Reprice</button></td></tr>",
            p.id,
            escape_html(&p.slug),
            escape_html(&p.base_url),
            if p.enabled { "ENABLED" } else { "DISABLED" },
            p.id
        ));
    }
    if prov_rows.is_empty() {
        prov_rows.push_str("<tr><td colspan=\"5\">No providers configured yet.</td></tr>");
    }

    let mut model_rows = String::new();
    for m in models {
        let mode_badge = if m.auto_markup_enabled {
            let pct = format_bps_as_percent(m.markup_bps.unwrap_or(default_markup_bps));
            let eff_fixed = m.fixed_markup.resolve_with_defaults(default_fixed_nano);
            let fixed_suffix = if !eff_fixed.is_zero() {
                format!(
                    " +${}/${}/${}",
                    format_rate_per_million(eff_fixed.input_nano),
                    format_rate_per_million(eff_fixed.output_nano),
                    format_rate_per_million(eff_fixed.cached_input_nano),
                )
            } else {
                String::new()
            };
            format!(
                "<span class=\"badge badge-auto\">AUTO +{pct}%{fixed_suffix} ({})</span>",
                m.auto_price_basis.as_str()
            )
        } else {
            "<span class=\"badge\">MANUAL</span>".to_string()
        };
        let warn_badge = if m.has_margin_warning {
            " <span class=\"badge badge-warn\">SELL &lt; COST!</span>"
        } else {
            ""
        };
        model_rows.push_str(&format!(
            "<tr><td>{}</td><td><code>{}</code></td><td>{}{}</td><td>${} / ${} / ${}</td><td>{}</td></tr>",
            m.id,
            escape_html(&m.slug),
            mode_badge,
            warn_badge,
            format_rate_per_million(m.current_sell.input_nano),
            format_rate_per_million(m.current_sell.output_nano),
            format_rate_per_million(m.current_sell.cached_input_nano),
            if m.enabled { "PUBLIC" } else { "HIDDEN" },
        ));
    }
    if model_rows.is_empty() {
        model_rows.push_str("<tr><td colspan=\"5\">No public models created yet.</td></tr>");
    }

    let mut pm_rows = String::new();
    for pm in provider_models {
        pm_rows.push_str(&format!(
            "<tr><td>{}</td><td>{}</td><td><code>{}</code></td><td>${} / ${} / ${}</td><td>{}</td></tr>",
            pm.id,
            escape_html(&pm.provider_slug),
            escape_html(&pm.upstream_model_id),
            format_rate_per_million(pm.cost.input_nano),
            format_rate_per_million(pm.cost.output_nano),
            format_rate_per_million(pm.cost.cached_input_nano),
            escape_html(&pm.cost_source),
        ));
    }
    if pm_rows.is_empty() {
        pm_rows.push_str(
            "<tr><td colspan=\"5\">No upstream models imported yet — add a provider and click Sync /models.</td></tr>",
        );
    }

    let mut model_options = String::new();
    for m in models {
        model_options.push_str(&format!(
            "<option value=\"{}\">{} — {}</option>",
            m.id,
            m.id,
            escape_html(&m.slug)
        ));
    }
    if model_options.is_empty() {
        model_options.push_str("<option value=\"\">Create a public model first</option>");
    }

    let settings_note = if staff.role.is_admin() {
        format!(
            r#"<div class="row-form">
              <label><input type="checkbox" id="autoSyncChk" {chk}> Enable periodic provider price check</label>
              <label>Interval (sec): <input id="autoSyncInt" type="number" value="{auto_sync_interval_sec}" style="width:95px"></label>
              <label>Default Markup (%): <input id="defMarkupPct" type="text" value="{default_markup_pct}" style="width:75px"></label>
              <label>Fixed In ($/1M): <input id="defFixIn" type="text" value="{def_fix_in}" style="width:75px"></label>
              <label>Fixed Out ($/1M): <input id="defFixOut" type="text" value="{def_fix_out}" style="width:75px"></label>
              <label>Fixed Cached ($/1M): <input id="defFixCache" type="text" value="{def_fix_cache}" style="width:75px"></label>
              <button onclick="saveAutoSettings()">Save Global Auto-Markup</button>
              <button onclick="syncAllProviders()">Sync All Providers &amp; Reprice Now</button>
            </div>"#,
            chk = if auto_sync_enabled { "checked" } else { "" },
        )
    } else {
        format!(
            "<p>Global Auto-Price Sync: <b>{}</b> · Interval: <b>{}s</b> · Default Markup: <b>+{}%</b> + Fixed <b>${} / ${} / ${} per 1M</b> (Admin-only to edit) <button onclick=\"syncAllProviders()\">Sync All Providers Now</button></p>",
            if auto_sync_enabled {
                "ENABLED"
            } else {
                "DISABLED"
            },
            auto_sync_interval_sec,
            default_markup_pct,
            def_fix_in,
            def_fix_out,
            def_fix_cache
        )
    };

    format!(
        r#"<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Admin Console — Ostium</title><style>{BRUTALIST_CSS}</style></head>
<body><div class="wrap">
  <header class="bar">
    <div><h1>OSTIUM CONTROL ROOM</h1><div>Staff: <b>{email}</b> (<code>{role}</code>)</div></div>
    <div><a class="btn" href="/app">User View</a> <a class="btn" href="/">Landing</a></div>
  </header>

  <div class="grid">
    <div class="card"><div>Users</div><div class="stat">{users}</div></div>
    <div class="card"><div>Requests</div><div class="stat">{reqs}</div></div>
    <div class="card"><div>Revenue (USD)</div><div class="stat">${rev}</div></div>
    <div class="card"><div>Upstream Cost / Margin</div><div class="stat">${cost} / ${margin}</div></div>
  </div>

  <div class="card">
    <h2>Automatic Provider Price Check, 50% Markup &amp; Fixed-Point Add-ons</h2>
    <p>When enabled, Ostium checks upstream <code>GET /models</code> prices and automatically sets public model prices to <code>provider_cost * (1 + markup%) + fixed_per_1M</code> for Input, Output, and Cached tokens.</p>
    {settings_note}
  </div>

  <div class="card">
    <h2>Upstream Providers</h2>
    <table>
      <thead><tr><th>ID</th><th>Slug</th><th>Base URL</th><th>Status</th><th>Price Sync</th></tr></thead>
      <tbody>{prov_rows}</tbody>
    </table>
    <div class="row-form">
      <input id="pName" placeholder="Name (e.g. Relace)">
      <input id="pSlug" placeholder="slug (e.g. relace)">
      <input id="pUrl" placeholder="https://models.relace.ai/v1" style="width:260px">
      <input id="pKey" type="password" placeholder="Upstream API Key">
      <button onclick="addProvider()">+ Add Provider</button>
    </div>
  </div>

  <div class="card">
    <h2>Public Catalog &amp; Markup Configuration</h2>
    <table>
      <thead><tr><th>ID</th><th>Public Slug</th><th>Pricing Mode</th><th>Sell (In / Out / Cache per 1M)</th><th>Visibility</th></tr></thead>
      <tbody>{model_rows}</tbody>
    </table>
    <div class="row-form">
      <input id="mSlug" placeholder="public-slug">
      <input id="mName" placeholder="Display Name">
      <label><input type="checkbox" id="mAuto" checked> Auto-Markup</label>
      <input id="mPct" placeholder="Markup % (e.g. 50)" value="{default_markup_pct}" style="width:120px">
      <input id="mFixIn" placeholder="+Fixed In $/1M" value="{def_fix_in}" style="width:115px">
      <input id="mFixOut" placeholder="+Fixed Out $/1M" value="{def_fix_out}" style="width:120px">
      <input id="mFixCache" placeholder="+Fixed Cached $/1M" value="{def_fix_cache}" style="width:135px">
      <select id="mBasis"><option value="max">Max target cost (safe)</option><option value="weighted">Weighted average cost</option></select>
      <button onclick="addModel()">+ Create Public Model</button>
    </div>
  </div>

  <div class="card">
    <h2>Upstream Models &amp; Target Routing</h2>
    <p>After creating a public model above, link it to one or more synced upstream models here. Linking immediately applies auto-markup and publishes selling prices on <code>/v1/models</code>.</p>
    <table>
      <thead><tr><th>ID</th><th>Provider</th><th>Upstream Model</th><th>Cost (In / Out / Cache per 1M)</th><th>Source</th></tr></thead>
      <tbody>{pm_rows}</tbody>
    </table>
    <div class="row-form">
      <select id="tModelId">{model_options}</select>
      <label>Provider Model ID: <input id="tPmId" type="number" min="1" style="width:85px"></label>
      <label>Weight (0–100): <input id="tWeight" type="number" min="0" max="100" value="100" style="width:75px"></label>
      <label>Priority: <input id="tPriority" type="number" value="0" style="width:75px"></label>
      <label><input type="checkbox" id="tEnabled" checked> Enabled</label>
      <button onclick="linkTarget()">+ Link Target &amp; Reprice</button>
    </div>
  </div>
</div>
<script>{CLIENT_HELPER_JS}
async function saveAutoSettings() {{
  const payload = {{
    auto_price_sync_enabled: document.getElementById('autoSyncChk').checked,
    auto_price_sync_interval_sec: parseInt(document.getElementById('autoSyncInt').value || '3600', 10),
    default_markup_percent: document.getElementById('defMarkupPct').value,
    default_fixed_input_per_million: document.getElementById('defFixIn').value,
    default_fixed_output_per_million: document.getElementById('defFixOut').value,
    default_fixed_cached_input_per_million: document.getElementById('defFixCache').value
  }};
  if (await apiPost('/admin/api/settings', payload)) {{
    location.reload();
  }}
}}
async function syncProvider(id) {{
  const rep = await apiPost('/admin/api/providers/' + id + '/sync', {{}});
  if (rep) {{ alert('Synced ' + rep.costs_synced + ' model costs; repriced ' + rep.reprice.models_repriced + ' public models.'); location.reload(); }}
}}
async function syncAllProviders() {{
  const rep = await apiPost('/admin/api/pricing/sync-all', {{}});
  if (rep) {{ alert('Completed provider price sync across ' + rep.providers_synced + ' providers.'); location.reload(); }}
}}
async function addProvider() {{
  const payload = {{
    name: document.getElementById('pName').value,
    slug: document.getElementById('pSlug').value,
    base_url: document.getElementById('pUrl').value,
    api_key: document.getElementById('pKey').value,
    enabled: true
  }};
  if (await apiPost('/admin/api/providers', payload)) location.reload();
}}
async function addModel() {{
  const payload = {{
    slug: document.getElementById('mSlug').value,
    display_name: document.getElementById('mName').value,
    auto_markup_enabled: document.getElementById('mAuto').checked,
    markup_percent: document.getElementById('mPct').value,
    fixed_input_per_million: document.getElementById('mFixIn').value,
    fixed_output_per_million: document.getElementById('mFixOut').value,
    fixed_cached_input_per_million: document.getElementById('mFixCache').value,
    auto_price_basis: document.getElementById('mBasis').value,
    enabled: true
  }};
  if (await apiPost('/admin/api/models', payload)) location.reload();
}}
async function linkTarget() {{
  const modelId = document.getElementById('tModelId').value;
  if (!modelId) {{ alert('Create a public model first.'); return; }}
  const payload = {{
    provider_model_id: parseInt(document.getElementById('tPmId').value, 10),
    weight: parseInt(document.getElementById('tWeight').value || '100', 10),
    priority: parseInt(document.getElementById('tPriority').value || '0', 10),
    enabled: document.getElementById('tEnabled').checked
  }};
  if (await apiPost('/admin/api/models/' + modelId + '/targets', payload)) location.reload();
}}
</script></body></html>"#,
        email = escape_html(&staff.email),
        role = staff.role.as_str(),
        users = overview.total_users,
        reqs = overview.total_requests,
        rev = format_nano_usd(overview.total_charge_nano),
        cost = format_nano_usd(overview.total_cost_nano),
        margin = format_nano_usd(overview.total_margin_nano),
    )
}
