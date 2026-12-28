'use strict';
const byId = (id) => document.getElementById(id);
const notice = byId('notice');
const output = byId('result');
const messages = new Map([
  ['disabled', 'Disabled by the operator.'],
  ['needs_configuration', 'Needs configuration.'],
  ['selection_changed', 'Source revisions changed. Review a new preview; this selection was not applied.'],
  ['selection_unavailable', 'Selection is unavailable. Make a new preview.'],
  ['already_bound', 'A working set already exists. It was not replaced.'],
  ['index_not_current', 'The selected working set does not have a current MiniLM index.'],
  ['index_query_required', 'The model is present. A matching index and successful query are still required.'],
  ['model_unavailable', 'The pinned local model is unavailable.'],
  ['model_absent', 'The pinned local model is not installed.'],
  ['model_corrupt', 'The local model did not pass integrity verification.'],
  ['model_incomplete', 'The local model is incomplete.'],
  ['runtime_missing', 'The local MiniLM runtime is unavailable.'],
  ['source_unavailable', 'The scoped source is not available.'],
  ['source_not_supported', 'This backend does not support cognition through this dashboard.'],
  ['receipt_backend_unsupported', 'Evidence receipts are currently available only for Native sources.'],
  ['exact_metadata_check_required', 'Preview requires an exact revision check. Run a preview to verify access.'],
  ['exact_metadata_unavailable', 'The authority did not verify its identity and exact revision metadata.'],
  ['insufficient_space', 'Not enough local disk space. The index was not replaced.'],
  ['download_failed', 'The model download failed. The index was not replaced.'],
  ['verification_failed', 'The downloaded files did not match the pins. The index was not replaced.'],
  ['conflict', 'That name or request conflicts with stored state. Nothing was changed.'],
  ['lifecycle_not_configured', 'Working-set lifecycle management is not configured on this host.'],
]);
const LIFECYCLE_WRITES = ['lifecycle.bind', 'lifecycle.recheck', 'lifecycle.forget', 'lifecycle.tick'];
const NAME = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
let lifecycleOn = false;
let handle = null;
let generation = 0;
let request = null;
let canBind = false;
let didBind = false;
let planned = false;
let feedbackTicket = null;
let selectedRefs = [];
let mutation = false;

function resetResult() {
  output.textContent = '';
  output.hidden = true;
  notice.textContent = '';
  feedbackTicket = null;
  byId('feedback').hidden = true;
  byId('receipt-citations').hidden = true;
  byId('receipt-citation-list').replaceChildren();
}
function show(data) {
  output.textContent = JSON.stringify(data, null, 2);
  output.hidden = false;
}
function resetSelection() {
  byId('access-model').textContent = 'Run a contextual search to verify the model for this selection.';
  handle = null;
  didBind = false;
  planned = false;
  byId('bind').disabled = true;
  byId('model-rebuild').hidden = true;
  byId('review').hidden = true;
  byId('transition').hidden = true;
  byId('lifecycle-bind').hidden = true;
  byId('lifecycle-bind-confirm').checked = false;
  byId('lifecycle-bind-button').disabled = true;
  byId('lifecycle-name').value = '';
  selectedRefs = [];
  byId('refs').replaceChildren();
  for (const id of ['transition-from', 'transition-to']) byId(id).replaceChildren();
  byId('options').value = '';
  resetResult();
}
function clearLifecycle() {
  lifecycleOn = false;
  byId('lifecycle').hidden = true;
  for (const id of ['lifecycle-sets', 'lifecycle-maintenance', 'lifecycle-history']) byId(id).replaceChildren();
  byId('lifecycle-history-state').textContent = '';
  byId('lifecycle-tick-confirm').checked = false;
  byId('lifecycle-tick').disabled = true;
  byId('access-audit').textContent = 'Session closed.';
  byId('access-maintenance').textContent = 'Session closed.';
}
function item(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
function when(epoch) { return epoch ? new Date(epoch * 1000).toISOString() : 'not scheduled'; }
function renderSets(data) {
  const list = byId('lifecycle-sets');
  list.replaceChildren();
  if (!data.sets.length) list.append(item('li', 'No working sets are recorded for this scope.'));
  for (const set of data.sets) {
    const li = document.createElement('li');
    const sched = set.schedule ? `last check ${set.schedule.last_status || 'never'} at ${set.schedule.last_checked ? when(set.schedule.last_checked) : 'never'}; next due ${when(set.schedule.next_due)}; ${set.schedule.failures} failure(s)` : 'not scheduled';
    li.append(item('strong', set.set_id), item('span', ` · ${set.state} · generation ${set.generation} · ${sched}`));
    const refs = document.createElement('ul');
    for (const ref of set.refs) refs.append(item('li', `${ref.id} · revision ${ref.revision}`));
    for (const bad of set.invalid) refs.append(item('li', `invalid ${bad.id_digest}: ${bad.reason}`));
    li.append(refs);
    if (set.state === 'active') {
      const recheck = item('button', 'Recheck exactly');
      recheck.type = 'button';
      recheck.addEventListener('click', () => lifecycleAct('lifecycle.recheck', {set_id: set.set_id}, (r) => `Recheck of ${set.set_id}: ${r.status}.`));
      li.append(recheck);
    }
    if (set.state !== 'forgotten') {
      const forget = item('button', 'Forget');
      forget.type = 'button';
      forget.addEventListener('click', () => {
        if (!window.confirm(`Forget working set ${set.set_id}? Derived state is removed.`)) return;
        lifecycleAct('lifecycle.forget', {set_id: set.set_id, request_id: crypto.randomUUID()}, (r) => `Forget of ${set.set_id}: ${r.status}.`);
      });
      li.append(forget);
    }
    list.append(li);
  }
  if (data.truncated) list.append(item('li', 'List truncated at 256 sets.'));
}
function renderMaintenance(m) {
  const dl = byId('lifecycle-maintenance');
  dl.replaceChildren();
  const rows = [['Policy', !m.configured ? 'None. No maintenance can run.' : m.active ? `Active, authorized by ${m.authorized_by}; up to ${m.max_items} item(s) every ${m.interval_s}s.` : 'Configured but expired or inactive. Nothing runs.']];
  if (m.configured) {
    rows.push(['Allowed', Object.entries(m.switches).filter(([, on]) => on).map(([name]) => name).join(', ') || 'nothing']);
    if (m.personal_owner) rows.push(['Personal owner', m.personal_owner]);
    if (m.expires_at) rows.push(['Expires', when(m.expires_at)]);
  }
  rows.push(['Candidate adjudicator', m.adjudicator_configured ? `Configured; ${m.queued_candidates} queued.` : 'Not configured.']);
  rows.push(['Adjudication resume', m.adjudicate.resume_pending ? 'Pending' : 'None', 'Materialization resume', m.materialize.resume_pending ? 'Pending' : 'None']);
  for (const [name, value, name2, value2] of rows) {
    dl.append(item('dt', name), item('dd', value));
    if (name2) dl.append(item('dt', name2), item('dd', value2));
  }
  byId('access-maintenance').textContent = m.configured && m.active ? 'Operator policy is active. A pass runs only when you confirm it.' : 'No active operator policy; no maintenance runs.';
  byId('lifecycle-tick').disabled = !(m.configured && m.active) || !byId('lifecycle-tick-confirm').checked;
}
function renderHistory(h) {
  const list = byId('lifecycle-history');
  list.replaceChildren();
  const state = byId('lifecycle-history-state');
  if (h.state !== 'ok') {
    state.textContent = h.state === 'not_configured' ? 'No candidate adjudicator is configured; no decision history is recorded here.' : 'History unavailable for this scope.';
    byId('access-audit').textContent = state.textContent;
    return;
  }
  state.textContent = h.entries.length ? `${h.entries.length} recorded decision(s)${h.truncated ? '; older candidates were not scanned' : ''}.` : 'No decisions have been recorded.';
  byId('access-audit').textContent = state.textContent;
  for (const entry of h.entries) {
    const outcome = entry.outcome ? `${entry.outcome.decision}${entry.outcome.duplicate_of ? ' of ' + entry.outcome.duplicate_of : ''}` : 'intent recorded, outcome pending';
    list.append(item('li', `${entry.candidate_id} · ${entry.action} · ${outcome} · authorized by ${entry.authorized_by} · policy ${entry.policy_version}`));
  }
}
function loadLifecycle() {
  if (!lifecycleOn) return;
  void run('lifecycle.status', {}, (data) => {
    if (data.status !== 'ok' || !Array.isArray(data.sets) || !data.maintenance) return false;
    renderSets(data);
    renderMaintenance(data.maintenance);
    void run('lifecycle.history', {}, (reply) => {
      if (reply.status !== 'ok' || !reply.history) return false;
      renderHistory(reply.history);
      return true;
    });
    return true;
  });
}
function lifecycleAct(action, args, describe) {
  if (!lifecycleOn || mutation) return;
  void run(action, {...args, confirm: true}, (data) => {
    const done = ['bound', 'ok', 'forgotten', 'invalidated', 'unavailable', 'scope_mismatch', 'not_found', 'disabled'].includes(data.status);
    if (!done) return false;
    notice.textContent = describe(data);
    setTimeout(loadLifecycle, 0);
    return true;
  });
}
let closed = false;
function closeWorkspace() {
  closed = true;
  ++generation;
  if (request) request.abort();
  resetSelection();
  canBind = false;
  clearLifecycle();
  byId('query').value = '';
  byId('operator').hidden = true;
  byId('preview-button').disabled = true;
  byId('access-read').textContent = 'Session closed.';
  byId('access-write').textContent = 'Session closed.';
  byId('state').textContent = 'Session closed.';
}
byId('logout').addEventListener('click', async () => {
  closeWorkspace();
  byId('logout').disabled = true;
  try {
    const response = await fetch('/api/logout', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: {'Content-Type': 'application/json', 'X-Palimpsest-UI': '1'}, body: '{}',
    });
    if (response.ok && (await response.json()).ok === true) {
      byId('state').textContent = 'Signed out.';
      return;
    }
  } catch { /* Keep evidence hidden even if the server is unreachable. */ }
  byId('state').textContent = 'Sign-out not confirmed. Try again.';
  byId('logout').disabled = false;
});
async function run(action, args, onOk) {
  if (closed) return;
  if (mutation) return;
  const writes = ['bind', 'feedback', 'transition', 'model.rebuild', ...LIFECYCLE_WRITES].includes(action);
  const managing = action.startsWith('lifecycle.');
  mutation = writes;
  const seq = ++generation;
  if (request) request.abort();
  const active = new AbortController();
  request = active;
  try {
    const response = await fetch('/api/cognition', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', signal: active.signal,
      headers: {'Content-Type': 'application/json', 'X-Palimpsest-UI': '1'},
      body: JSON.stringify({action, args}),
    });
    if (seq !== generation) return;
    if (!response.ok) {
      if (response.status === 401 || response.status === 403) closeWorkspace();
      else resetSelection();
      notice.textContent = response.status === 401 ? 'Sign in again from the memory dashboard.' : 'Request refused.';
      return;
    }
    const data = await response.json();
    if (seq !== generation) return;
    if (managing && data.status === 'selection_unavailable') {
      // Fail closed: management data is withheld, not replaced by a guess.
      clearLifecycle();
      notice.textContent = 'Management request refused or unavailable. Nothing was changed or shown; sign in again if this persists.';
      return;
    }
    if (data.status === 'selection_changed' || data.status === 'selection_unavailable' ||
        data.state === 'disabled' || data.reason === 'source_unavailable') resetSelection();
    if (!onOk(data)) {
      notice.textContent = messages.get(data.reason) || messages.get(data.status) || messages.get(data.state) || 'Operation unavailable.';
    }
  } catch (error) {
    if (seq === generation && error.name !== 'AbortError') notice.textContent = 'Dashboard request failed; no action was retried.';
  } finally {
    if (request === active) request = null;
    if (writes) mutation = false;
  }
}
void run('status', {}, (data) => {
  canBind = data.can_bind === true;
  byId('access-read').textContent = data.state === 'available' ? 'Preview and inspect selected sources.' : data.can_preview === true ? 'Read only. Preview checks exact revisions before showing any sources.' : 'Unavailable in this workspace.';
  byId('access-model').textContent = messages.get(data.contextual_token?.reason) || (data.contextual_token?.state === 'available' ? 'Available.' : 'Run a contextual search on an indexed selection to check the model and index.');
  byId('access-write').textContent = canBind ? 'Local management available. Saving requires confirmation.' : 'Unavailable in this session. Local management access is required.';
  byId('bind').hidden = !canBind;
  byId('operator').hidden = !canBind;
  lifecycleOn = canBind && data.lifecycle === true;
  byId('lifecycle').hidden = !lifecycleOn;
  if (lifecycleOn) setTimeout(loadLifecycle, 0);
  byId('preview-button').disabled = data.state !== 'available' && data.can_preview !== true;
  byId('state').textContent = data.state === 'available'
    ? `Available. Contextual tokens: ${messages.get(data.contextual_token?.reason) || 'Needs configuration.'}`
    : messages.get(data.reason) || messages.get(data.state) || 'Needs configuration.';
  return true;
});

byId('preview').addEventListener('submit', (event) => {
  event.preventDefault();
  if (mutation) return;
  resetSelection();
  defaults();
  void run('preview', {query: byId('query').value}, (data) => {
    if (data.status !== 'ok' || !Array.isArray(data.refs)) return false;
    if (!data.handle) { notice.textContent = 'No eligible source matched.'; return true; }
    handle = data.handle;
    selectedRefs = data.refs;
    if (!canBind) byId('state').textContent = 'Revisions verified. Previewing does not save a new working set.';
    for (const item of data.refs) {
      const li = document.createElement('li');
      li.textContent = `${item.id} · revision ${item.revision}`;
      byId('refs').append(li);
    }
    for (const id of ['transition-from', 'transition-to']) {
      const select = byId(id);
      select.replaceChildren(...selectedRefs.map((ref, i) => new Option(ref.id, String(i))));
    }
    if (selectedRefs.length > 1) byId('transition-to').selectedIndex = 1;
    defaults();
    byId('review').hidden = false;
    notice.textContent = `Read-only preview. Expires in ${data.expires_in} seconds.`;
    return true;
  });
});
byId('review-sources').addEventListener('click', () => {
  if (!handle) return;
  resetResult();
  void run('view', {handle, operation:'refs', args:{}}, (data) => {
    if (data.status !== 'ok') return false;
    show(data.result);
    byId('bind').disabled = !canBind || didBind;
    byId('lifecycle-bind').hidden = !lifecycleOn;
    syncLifecycleBind();
    return true;
  });
});
byId('receipt').addEventListener('click', () => {
  if (!handle) return;
  resetResult();
  void run('receipt', {handle}, (data) => {
    if (data.status !== 'ok' || !data.result || !Array.isArray(data.result.evidence)) return false;
    show(data.result);
    const list = byId('receipt-citation-list');
    for (const citation of data.result.evidence) {
      const row = document.createElement('li');
      const open = item('button', `${citation.id} · revision ${citation.revision}`);
      open.type = 'button';
      open.addEventListener('click', () => {
        void run('view', {handle, operation:'refs', args:{}}, (view) => {
          if (view.status !== 'ok' || !Array.isArray(view.result?.items)) return false;
          const source = view.result.items.find((candidate) =>
            candidate.id === citation.id && candidate.revision === citation.revision);
          if (!source) return false;
          row.replaceChildren(open, item('pre', source.content));
          notice.textContent = 'Exact cited source revision rechecked and opened.';
          return true;
        });
      });
      row.append(open);
      list.append(row);
    }
    byId('receipt-citations').hidden = data.result.evidence.length === 0;
    notice.textContent = 'Read-only receipt; citations and measured/configured limits only. No records were changed.';
    return true;
  });
});
function syncLifecycleBind() {
  byId('lifecycle-bind-button').disabled = !(handle && lifecycleOn && NAME.test(byId('lifecycle-name').value) &&
    byId('lifecycle-bind-confirm').checked);
}
byId('lifecycle-name').addEventListener('input', syncLifecycleBind);
byId('lifecycle-bind-confirm').addEventListener('change', syncLifecycleBind);
byId('lifecycle-bind-button').addEventListener('click', () => {
  const setId = byId('lifecycle-name').value;
  if (!handle || !lifecycleOn || !NAME.test(setId) || !byId('lifecycle-bind-confirm').checked) return;
  byId('lifecycle-bind-button').disabled = true;
  byId('lifecycle-bind-confirm').checked = false;
  lifecycleAct('lifecycle.bind', {handle, set_id: setId, request_id: crypto.randomUUID()}, (data) =>
    data.status === 'bound' ? `Working set ${setId} pinned to the exact reviewed revisions.` : 'Working set was not pinned. Review a new preview and try again.');
});
byId('lifecycle-refresh').addEventListener('click', loadLifecycle);
byId('lifecycle-tick-confirm').addEventListener('change', () => {
  byId('lifecycle-tick').disabled = !byId('lifecycle-tick-confirm').checked || byId('access-maintenance').textContent.startsWith('No active');
});
byId('lifecycle-tick').addEventListener('click', () => {
  if (!lifecycleOn || !byId('lifecycle-tick-confirm').checked) return;
  byId('lifecycle-tick-confirm').checked = false;
  byId('lifecycle-tick').disabled = true;
  lifecycleAct('lifecycle.tick', {}, (data) => data.status === 'disabled' ? 'No active operator policy; nothing ran.' :
    `Maintenance pass finished: ${(data.recheck || []).length} recheck(s), ${(data.adjudicate || []).length} adjudication(s).`);
});
byId('bind').addEventListener('click', () => {
  if (!handle || !canBind || didBind) return;
  byId('bind').disabled = true;
  void run('bind', {handle}, (data) => {
    if (data.status !== 'ok') return false;
    didBind = true;
    notice.textContent = 'The exact selected revisions were saved locally.';
    return true;
  });
});
function defaults() {
  const now = new Date().toISOString();
  const query = byId('query').value;
  const options = new Map([
    ['timeline.query', {valid_at:now}],
    ['timeline.range', {valid_from:'2000-01-01T00:00:00Z', valid_to:now}],
    ['practice.get_procedure', {procedure_id:'', version:''}],
    ['practice.get_outcome', {procedure_id:'', version:'', attempt_id:''}],
    ['practice.assess', {procedure_id:'', version:'', context:{}}],
    ['retrieve', {query}], ['token.search', {query}], ['prefetch', {source:selectedRefs[0] || {}}],
  ]);
  byId('options').value = JSON.stringify(options.get(byId('view-kind').value) || {}, null, 2);
}
byId('view-kind').addEventListener('change', defaults);
byId('operation').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!handle) return;
  resetResult();
  let args;
  try { args = JSON.parse(byId('options').value); } catch { notice.textContent = 'Enter a JSON object.'; return; }
  void run('view', {handle, operation:byId('view-kind').value, args}, (data) => {
    if (data.status !== 'ok') return false;
    show(data.result);
    if (canBind && data.feedback_ticket && data.feedback_target) {
      feedbackTicket = data.feedback_ticket;
      byId('feedback-target').textContent = `Feedback for ${data.feedback_target.channel}: ${data.feedback_target.ref.id}, revision ${data.feedback_target.ref.revision}`;
      byId('feedback').hidden = false;
    }
    if (canBind && selectedRefs.length > 1 && data.storage === 'bound') byId('transition').hidden = false;
    if (data.contextual_token?.state === 'available') byId('access-model').textContent = 'Verified for this selection · local MiniLM';
    notice.textContent = data.contextual_token?.state === 'available'
      ? `Available: ${data.contextual_token.fingerprint}`
      : data.storage === 'bound' ? 'Bound working set.' : 'Preview only; no stored observations were added.';
    return true;
  });
});
byId('transition').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!handle || !canBind || mutation) return;
  const source = selectedRefs[Number(byId('transition-from').value)];
  const target = selectedRefs[Number(byId('transition-to').value)];
  if (!source || !target || source.id === target.id) { notice.textContent = 'Select two distinct sources.'; return; }
  void run('transition', {handle, source, target, event_id:crypto.randomUUID()}, (data) => {
    if (data.status !== 'ok') return false;
    notice.textContent = 'One explicit transition recorded for this browser session.';
    return true;
  });
});
function recordFeedback(helpful) {
  if (!handle || !feedbackTicket || !canBind) return;
  const ticket = feedbackTicket;
  feedbackTicket = null;
  byId('feedback').hidden = true;
  void run('feedback', {handle, ticket, helpful}, (data) => {
    if (data.status !== 'ok') return false;
    notice.textContent = 'Feedback recorded locally.';
    return true;
  });
}
byId('helpful').addEventListener('click', () => recordFeedback(true));
byId('unhelpful').addEventListener('click', () => recordFeedback(false));
byId('model-plan').addEventListener('click', () => {
  if (!handle) return;
  resetResult();
  planned = false;
  byId('model-rebuild').hidden = true;
  void run('model.plan', {handle}, (data) => {
    if (data.status !== 'ok') return false;
    show(data.plan);
    planned = true;
    byId('model-rebuild').hidden = false;
    return true;
  });
});
byId('model-rebuild').addEventListener('click', () => {
  if (!handle || !planned) return;
  planned = false;
  byId('model-rebuild').hidden = true;
  notice.textContent = 'Rebuilding: waiting for verification and activation…';
  void run('model.rebuild', {handle}, (data) => {
    if (data.status !== 'ok') return false;
    notice.textContent = 'Index rebuilt. Run a contextual token query to verify readiness.';
    show({fingerprint:data.fingerprint});
    return true;
  });
});
window.addEventListener('pagehide', () => {
  ++generation;
  if (request) request.abort();
  resetSelection();
});
window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
