import { esc } from './utils.js';

const STATUS_LABEL = {
  ok: 'OK',
  info: 'Info',
  warn: 'Warning',
  alert: 'Alert',
};

export function renderGuardrailBanner(guardrails, { compact = false } = {}) {
  if (!guardrails || !Array.isArray(guardrails.checks) || !guardrails.checks.length) {
    return '';
  }
  const warnings = (guardrails.warnings && guardrails.warnings.length)
    ? guardrails.warnings
    : guardrails.checks.filter(c => c.status === 'warn' || c.status === 'alert');
  const infos = guardrails.checks.filter(c => c.status === 'info');
  const rows = (warnings.length ? warnings : []).concat(compact ? [] : infos);
  if (!rows.length && compact) return '';

  const severity = guardrails.severity || (warnings.length ? 'warn' : 'ok');
  const heading = warnings.length
    ? 'Advisory guardrails — review before confirming'
    : 'Advisory guardrails — no threshold warnings';

  const badges = guardrails.checks.map(c => {
    const st = c.status || 'ok';
    return `<span class="gr-badge gr-badge-${esc(st)}" title="${esc(c.message || '')}">${esc(c.title || c.id)} · ${esc(STATUS_LABEL[st] || st)}</span>`;
  }).join('');

  const body = rows.map(c =>
    `<div class="gr-check gr-check-${esc(c.status || 'ok')}">` +
      `<div class="gr-check-title">${esc(c.title || c.id)}</div>` +
      `<div class="gr-check-msg">${esc(c.message || '')}</div>` +
    `</div>`
  ).join('');

  return (
    `<div class="gr-banner gr-banner-${esc(severity)}" role="status">` +
      `<div class="gr-banner-head">${esc(heading)}</div>` +
      `<div class="gr-badges">${badges}</div>` +
      (body ? `<div class="gr-checks">${body}</div>` : '') +
      `<div class="gr-footnote">These checks are advisory only and do not block order submission.</div>` +
    `</div>`
  );
}

export function renderSuggestionGuardrailBadges(guardrails) {
  if (!guardrails || !Array.isArray(guardrails.warnings) || !guardrails.warnings.length) {
    return '';
  }
  return '<div class="gr-suggest-badges">' + guardrails.warnings.map(w =>
    `<span class="gr-badge gr-badge-${esc(w.status || 'warn')}">${esc(w.title || w.id)}</span>`
  ).join('') + '</div>';
}

export async function fetchGuardrails(payload) {
  try {
    const res = await fetch('/api/guardrails/evaluate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok && data.error) {
      return {
        advisory: true,
        blocking: false,
        ok: true,
        severity: 'info',
        checks: [{
          id: 'data',
          status: 'info',
          title: 'Guardrails',
          message: data.error,
          details: {},
        }],
        warnings: [],
      };
    }
    return data;
  } catch (e) {
    return {
      advisory: true,
      blocking: false,
      ok: true,
      severity: 'info',
      checks: [{
        id: 'data',
        status: 'info',
        title: 'Guardrails',
        message: 'Could not load guardrail checks: ' + (e && e.message ? e.message : e),
        details: {},
      }],
      warnings: [],
    };
  }
}

export async function fillGuardrailSlot(slotId, payload) {
  const slot = document.getElementById(slotId);
  if (!slot) return;
  slot.innerHTML = '<div class="gr-loading">Checking portfolio guardrails…</div>';
  const data = await fetchGuardrails(payload);
  slot.innerHTML = renderGuardrailBanner(data);
}
