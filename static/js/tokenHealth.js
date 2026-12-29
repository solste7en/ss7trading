import { esc, fetchJson } from './utils.js';

const POLL_MS = 15 * 60 * 1000;
const BANNER_TITLES = {
  warning: 'Schwab login expires soon',
  critical: 'Schwab login expires very soon',
  expired: 'Schwab login expired',
  missing: 'Schwab login required',
  malformed: 'Schwab token file is unusable',
  unreadable: 'Schwab token file cannot be read',
  revoked: 'Schwab login was revoked',
};

function formatExpiry(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function bannerBody(data) {
  const status = data.status;
  const remaining = data.remaining_human;
  const expiry = formatExpiry(data.expires_at);
  const when = expiry ? ' (' + expiry + ')' : '';
  if (status === 'warning') {
    return 'Schwab refresh token expires in ' + (remaining || 'under 48 hours') + when +
      '. Syncs and API calls will fail after that.';
  }
  if (status === 'critical') {
    return 'Schwab refresh token expires in ' + (remaining || 'under 12 hours') + when +
      '. Re-authenticate now so syncs and automation keep working.';
  }
  if (status === 'expired') {
    return 'Schwab refresh token expired' + when +
      '. Syncs and API calls will fail until you log in again.';
  }
  if (status === 'missing') {
    return 'No Schwab token file was found. Complete the one-time OAuth login to restore syncs.';
  }
  if (status === 'revoked') {
    return 'Schwab token was revoked and can no longer refresh. Log in again to restore syncs.';
  }
  if (status === 'malformed' || status === 'unreadable') {
    return data.message || 'Schwab token file cannot be used. Re-authenticate to restore syncs.';
  }
  return data.message || 'Schwab login needs attention.';
}

function renderTokenHealth(el, data) {
  if (!el) return;
  if (!data || data.status === 'ok' || data.healthy || data.show_banner === false) {
    el.hidden = true;
    el.className = 'token-health-banner';
    el.setAttribute('role', 'status');
    el.innerHTML = '';
    return;
  }

  const status = data.status || 'warning';
  const title = BANNER_TITLES[status] || 'Schwab login needs attention';
  const metaParts = [];
  if (data.timestamp_source === 'file_mtime') {
    metaParts.push('age estimated from token file time');
  }
  metaParts.push(
    'Re-authenticate with <code>' + esc(data.reauth_command || 'python3 -m core.auth') + '</code>'
  );

  el.hidden = false;
  el.className = 'token-health-banner token-health-banner--' + status;
  el.setAttribute('role', status === 'warning' ? 'status' : 'alert');
  el.innerHTML =
    '<div class="token-health-banner__title">' + esc(title) + '</div>' +
    '<p class="token-health-banner__body">' + esc(bannerBody(data)) + '</p>' +
    '<div class="token-health-banner__meta">' + metaParts.join(' · ') + '</div>';
}

export async function loadTokenHealth() {
  const el = document.getElementById('token-health-banner');
  if (!el) return;
  try {
    const data = await fetchJson('/api/auth/token-status');
    renderTokenHealth(el, data);
  } catch (_) {
    // Status endpoint failure should not block the dashboard or flash a false alarm.
    el.hidden = true;
  }
}

export function startTokenHealthMonitor() {
  loadTokenHealth();
  setInterval(loadTokenHealth, POLL_MS);
}
