(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = { csrf: null, preview: null, busy: false };
  const messages = new Map([
    ['invalid_request', 'Check the input and try again.'],
    ['unauthenticated', 'Sign in with a valid review code.'],
    ['request_denied', 'This account is not permitted to review this proposal.'],
    ['not_found', 'Proposal not found.'],
    ['conflict', 'The proposal changed, expired, or was already decided. Fetch a fresh preview to review a pending revision.'],
    ['unavailable', 'Review service is temporarily unavailable.'],
  ]);
  const status = (message, focus = false) => {
    $('status').textContent = message;
    if (focus) $('status').focus();
  };
  const report = (error) => {
    if (error.code === 'unauthenticated') setSession(null);
    status(messages.get(error.code) ?? 'The request could not be completed.', true);
  };
  const escapeControls = (value) => String(value).replace(/[\\\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu,
    (char) => new Map([['\\', '\\\\'], ['\n', '\\n\n'], ['\r', '\\r'], ['\t', '\\t']]).get(char)
      ?? `\\u{${char.codePointAt(0).toString(16)}}`);
  async function request(path, options = {}) {
    const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store', redirect: 'error', ...options });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const error = new Error('review request failed');
      error.code = data.error;
      error.status = response.status;
      throw error;
    }
    return response.json();
  }
  const csrfHeader = () => ({ 'X-Palimpsest-Review-CSRF': state.csrf });
  const proposalPath = (id) => `/review/${encodeURIComponent(id)}`;
  function clearPreview(hide = true) {
    state.preview = null;
    $('approve').disabled = $('reject').disabled = true;
    if (hide) {
      $('preview').hidden = true;
      $('details').replaceChildren();
      for (const field of ['proposal-content', 'proposal-source', 'escaped-content', 'escaped-source']) {
        $(field).textContent = '';
      }
    }
  }
  function setSession(csrf) {
    state.csrf = csrf;
    $('access').hidden = Boolean(csrf);
    $('preview-button').disabled = $('receipt-button').disabled = !csrf;
    if (!csrf) clearPreview();
  }
  function render(data) {
    state.preview = data;
    const fields = [
      ['Proposal ID', data.proposal_id], ['Category', data.category], ['Proposer', data.proposer],
      ['Proposer deployment', data.proposer_deployment], ['Project', data.project], ['Authority', data.authority_id],
      ['Namespace', data.namespace], ['Workspace', data.workspace], ['Source turn', data.source_turn_id],
      ['Revision', data.revision], ['Statement SHA-256', data.statement_sha256],
      ['Preview expires (UTC)', data.expires_at], ['Proposal expires (UTC)', data.proposal_expires_at ?? 'No separate deadline'],
    ];
    for (const [label, value] of fields) {
      const dt = document.createElement('dt'); dt.textContent = label;
      const dd = document.createElement('dd'); dd.textContent = escapeControls(value); dd.dir = 'auto';
      $('details').append(dt, dd);
    }
    $('proposal-content').textContent = data.content;
    $('proposal-source').textContent = data.source;
    $('escaped-content').textContent = escapeControls(data.content);
    $('escaped-source').textContent = escapeControls(data.source);
    $('preview').querySelector('details').open = false;
    $('preview').hidden = false; $('stale').hidden = true;
    $('approve').disabled = $('reject').disabled = false;
    status('Preview ready. Read the exact text and source, then choose a decision.');
    $('preview-title').focus();
  }
  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault(); if (state.busy) return; state.busy = true;
    try {
      const code = $('review-code').value;
      $('review-code').value = '';
      const data = await request('/review/session', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({code})});
      setSession(data.csrf);
      status('Secure review session started. Enter a proposal ID.');
      $('proposal-id').focus();
    } catch (error) { report(error); }
    finally { state.busy = false; }
  });
  $('lookup-form').addEventListener('submit', async (event) => {
    event.preventDefault(); if (!state.csrf || state.busy) return;
    state.busy = true; clearPreview(); status('Loading preview…');
    try { render(await request(proposalPath($('proposal-id').value), {headers: csrfHeader()})); }
    catch (error) { report(error); }
    finally { state.busy = false; }
  });
  function showReceipt(result, prefix) {
    const memory = result.memory_id ? ` Memory ${result.memory_id}.` : '';
    status(`${prefix}: ${result.state}. Event ${result.event_id}. ${result.decided_at}.${memory}`, true);
  }
  async function readReceipt(path) {
    try { showReceipt(await request(path, {headers: csrfHeader()}), 'Receipt found'); }
    catch (error) {
      if (error.status === 401) setSession(null);
      status(error.status === 404 ? 'No receipt is available. This does not prove that no decision was committed.'
        : 'Receipt unavailable. Do not resend the decision; check the receipt again when review access is restored.', true);
    }
  }
  $('receipt-button').addEventListener('click', async () => {
    if (!state.csrf || state.busy || !$('proposal-id').reportValidity()) return;
    state.busy = true; clearPreview();
    try { await readReceipt(`${proposalPath($('proposal-id').value)}/decision`); }
    finally { state.busy = false; }
  });
  async function decide(decision) {
    if (!state.preview || state.busy) return;
    const preview = state.preview;
    state.busy = true; clearPreview(false); status('Recording decision…');
    const path = `${proposalPath(preview.proposal_id)}/decision`;
    let key;
    try { key = crypto.randomUUID(); }
    catch (_) { status('This browser could not create a secure request ID. No decision was sent.', true); state.busy = false; return; }
    try {
      const result = await request(path, {
        method: 'POST', headers: {...csrfHeader(), 'Content-Type': 'application/json', 'Idempotency-Key': key},
        body: JSON.stringify({decision, review_token: preview.review_token}),
      });
      clearPreview(); showReceipt(result, 'Decision recorded');
    } catch (error) {
      if (!error.status || error.status >= 500) {
        clearPreview(); status('Decision response unavailable. Checking the receipt without resending.');
        await readReceipt(path);
      } else if (error.status === 409) {
        $('stale').hidden = false; report(error);
        $('preview-button').focus();
      } else { clearPreview(); report(error); }
    } finally { state.busy = false; }
  }
  $('approve').addEventListener('click', () => decide('approve'));
  $('reject').addEventListener('click', () => decide('reject'));
  (async () => {
    try {
      const data = await request('/review/session');
      if (!state.csrf) {
        setSession(data.csrf);
        status('Secure review session active. Preview a proposal or read a decision receipt.');
      }
    } catch (_) { /* Sign-in remains visible. */ }
  })();
})();
