/* Ostium control-plane helpers. Vanilla JS only — no external dependencies. */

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

async function logout() {
  await apiPost('/auth/logout', {});
  window.location.href = '/';
}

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
