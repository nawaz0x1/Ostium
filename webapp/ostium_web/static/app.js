/* Ostium control-plane helpers. Vanilla JS only — no external dependencies/CDNs.
 *
 * Exports: getCookie(name) -> reads readable cookies (ostium_csrf);
 *          apiPost(url, payload, method='POST') -> JSON fetch with X-CSRF-Token, alerts on error,
 *            returns parsed response object or null; used by landing/dashboard/auth forms;
 *          logout() -> POST /auth/logout (with CSRF) then redirects to /;
 *          copyText(text) -> clipboard copy with legacy execCommand fallback.
 */

/** Reads a cookie value by name (used for the JS-readable `ostium_csrf` token). */
function getCookie(name) {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = document.cookie.match(new RegExp('(?:^|;\\s*)' + escaped + '=([^;]*)'));
  return match ? decodeURIComponent(match[1]) : '';
}

/**
 * Send a JSON request to the control-plane API.
 * Automatically attaches `X-CSRF-Token` for non-GET requests.
 * Alerts on error and returns null; resolves to the parsed object on success.
 */
async function apiPost(url, payload, method = 'POST') {
  const upperMethod = String(method || 'POST').toUpperCase();
  const headers = { 'Content-Type': 'application/json' };
  if (upperMethod !== 'GET') {
    headers['X-CSRF-Token'] = getCookie('ostium_csrf');
  }
  const options = { method: upperMethod, headers, credentials: 'same-origin' };
  if (upperMethod !== 'GET' && upperMethod !== 'HEAD') {
    options.body = JSON.stringify(payload === undefined || payload === null ? {} : payload);
  }

  let res;
  try {
    res = await fetch(url, options);
  } catch (err) {
    alert('Network error: ' + (err && err.message ? err.message : 'request failed'));
    return null;
  }

  const raw = await res.text();
  let data = {};
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch (err) {
      data = { raw: raw };
    }
  }

  if (!res.ok) {
    let message = data && data.error;
    if (!message && data && data.detail) {
      message = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    }
    if (!message) message = res.statusText || ('HTTP ' + res.status);
    alert(message);
    return null;
  }

  if (data === null || data === undefined) return { ok: true };
  return data;
}

/** Clears the session via CSRF-protected POST /auth/logout and returns to landing. */
async function logout() {
  await apiPost('/auth/logout', {});
  window.location.href = '/';
}

/** Copies text to the clipboard (secure-context API with textarea fallback). */
async function copyText(text) {
  const value = text === undefined || text === null ? '' : String(text);
  if (!value) return false;
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch (err) {
      /* fall through to legacy copy */
    }
  }
  const ta = document.createElement('textarea');
  ta.value = value;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.top = '-1000px';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch (err) {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}


/* ── Light / dark theme toggle ─────────────────────────────────────────────
 * Default is the dark charcoal theme; "white mode" adds data-theme="light" on <html>.
 * Preference persists in localStorage so it follows the user across pages. */
function currentTheme() {
  return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
}
function updateThemeToggle() {
  const btn = document.getElementById('themeToggle');
  const label = document.getElementById('themeToggleLabel');
  const theme = currentTheme();
  if (label) label.textContent = theme === 'light' ? '☀ Light' : '☾ Dark';
  if (btn) {
    btn.setAttribute('aria-pressed', theme === 'light' ? 'true' : 'false');
    const configured = window.__ostiumConfiguredTheme || 'system';
    btn.title = (theme === 'light' ? 'Switch to dark mode' : 'Switch to light mode') +
      (configured === 'system' ? ' (currently following system preference)' : '');
  }
}
function applyTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('ostium-theme', next); } catch (e) { /* storage disabled */ }
  updateThemeToggle();
}
function toggleTheme() {
  applyTheme(currentTheme() === 'light' ? 'dark' : 'light');
}
document.addEventListener('DOMContentLoaded', updateThemeToggle);


/* ── Live wallet balance refresh ───────────────────────────────────────────
 * Polls /api/me while any [data-wallet] element is on the page, so admin
 * credits/top-ups appear in an already-open dashboard/billing/account tab.
 * Exact integer nano-USD formatting (no floats for money). */
function usdExactFromNano(nano) {
  const n = Number(nano || 0);
  const abs = Math.abs(n);
  const whole = Math.floor(abs / 1e9);
  const frac = abs % 1e9;
  let s = String(whole);
  if (frac !== 0) s += '.' + String(frac).padStart(9, '0').replace(/0+$/, '');
  return (n < 0 ? '-' : '') + s;
}
async function refreshWalletBalances() {
  if (!document.querySelector('[data-wallet]')) return;
  try {
    const res = await fetch('/api/me', {
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' },
    });
    if (!res.ok) return;
    const data = await res.json();
    const wallet = data && data.wallet ? data.wallet : {};
    document.querySelectorAll('[data-wallet]').forEach(function (el) {
      const key = el.dataset.wallet;
      if (Object.prototype.hasOwnProperty.call(wallet, key)) {
        el.textContent = '$' + usdExactFromNano(wallet[key]);
      }
    });
  } catch (e) {
    /* offline/transient error — keep displayed values */
  }
}
document.addEventListener('DOMContentLoaded', function () {
  if (document.querySelector('[data-wallet]')) {
    refreshWalletBalances();
    window.setInterval(refreshWalletBalances, 8000);
  }
});
document.addEventListener('visibilitychange', function () {
  if (!document.hidden) refreshWalletBalances();
});


/* ── Keep theme toggle label synced when OS changes theme (system mode) ── */
window.addEventListener('ostium-theme-changed', updateThemeToggle);

/* ── Ensure active sidebar item is visible on mobile horizontal sidebar ── */
function ensureActiveSidebarVisible() {
  const sb = document.querySelector('.app-sidebar');
  if (!sb) return;
  const active = sb.querySelector('.sidebar-link.active');
  if (!active || sb.scrollWidth <= sb.clientWidth) return;
  const sr = sb.getBoundingClientRect();
  const ar = active.getBoundingClientRect();
  if (ar.left < sr.left || ar.right > sr.right) {
    sb.scrollLeft = active.offsetLeft - (sb.clientWidth - active.offsetWidth) / 2;
  }
}
window.ensureActiveSidebarVisible = ensureActiveSidebarVisible;
document.addEventListener('DOMContentLoaded', function () {
  ensureActiveSidebarVisible();
  window.setTimeout(ensureActiveSidebarVisible, 120);
});

/* ── Clamp settings help tooltips within viewport (fixed coordinates) ───── */
function positionHelpTip(el) {
  if (!el) return;
  const rect = el.getBoundingClientRect();
  const tipWidth = Math.min(360, window.innerWidth - 24);
  const center = rect.left + rect.width / 2;
  const x = Math.min(Math.max(center, tipWidth / 2 + 12), window.innerWidth - tipWidth / 2 - 12);
  const y = Math.max(rect.top - 10, 76);
  el.style.setProperty('--tip-left', x + 'px');
  el.style.setProperty('--tip-top', y + 'px');
}
document.addEventListener('mouseover', function (ev) {
  const tip = ev.target && ev.target.closest ? ev.target.closest('.help-tip') : null;
  if (tip) positionHelpTip(tip);
});
document.addEventListener('focusin', function (ev) {
  const tip = ev.target && ev.target.closest ? ev.target.closest('.help-tip') : null;
  if (tip) positionHelpTip(tip);
});


/* ── Generic data-copy-text buttons (avoids dynamic inline onclick JS) ─── */
document.addEventListener('click', function (ev) {
  const target = ev.target && ev.target.closest ? ev.target.closest('[data-copy-text]') : null;
  if (!target) return;
  ev.preventDefault();
  copyText(target.dataset.copyText || '').then(function (ok) {
    if (ok) alert(target.dataset.copyAlert || 'Copied.');
  });
});
