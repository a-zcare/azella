'use strict';
// Azella Studio — Automation console. Plain DOM, no innerHTML with data.

const state = { token: sessionStorage.getItem('azella-token') || '', me: null, status: null, section: 'dashboard' };

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (k === 'class') node.className = v;
    else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) node.append(c instanceof Node ? c : String(c));
  return node;
}

async function api(path, options = {}) {
  const headers = { Authorization: 'Bearer ' + state.token };
  if (options.body && !(options.body instanceof FormData)) { headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.body); }
  const res = await fetch('/api/v1' + path, { ...options, headers });
  const type = res.headers.get('content-type') || '';
  const data = type.includes('json') ? await res.json() : await res.text();
  if (!res.ok) throw new Error((data && data.error) || data || res.statusText);
  return data;
}

const fmtTime = (t) => t ? new Date(t * 1000).toLocaleString() : '—';
const fmtBytes = (n) => n == null ? '—' : n > 1e9 ? (n / 1e9).toFixed(1) + ' GB' : n > 1e6 ? (n / 1e6).toFixed(1) + ' MB' : Math.round(n / 1e3) + ' kB';
const statusClass = (s) => ({ succeeded: 'ok', ok: 'ok', approved: 'ok', used: 'ok', failed: 'bad', rejected: 'bad', expired: 'bad', waiting_approval: 'warn', pending: 'warn' })[s] || '';

function table(columns, rows, empty = 'Nothing here yet.') {
  if (!rows || !rows.length) return el('p', { class: 'muted' }, empty);
  return el('table', {}, el('thead', {}, el('tr', {}, columns.map(c => el('th', {}, c[0])))),
    el('tbody', {}, rows.map(r => el('tr', {}, columns.map(c => el('td', {}, c[1](r)))))));
}

function errorBox(e) { return el('p', { class: 'error', role: 'alert' }, String(e.message || e)); }
function card(...children) { return el('div', { class: 'card' }, ...children); }

const installed = (m) => state.status && state.status.modules && state.status.modules[m] && state.status.modules[m].installed;
const connected = (name) => state.status && state.status.modules && (state.status.modules.integrations.connected || []).includes(name);

// Each section: [id, label, available(), render()]
const SECTIONS = [
  ['dashboard', 'Dashboard', () => true, renderDashboard],
  ['chat', 'AI Chat', () => true, renderChat],
  ['agents', 'Agents & tools', () => true, renderTools],
  ['tasks', 'Tasks', () => true, renderTasks],
  ['approvals', 'Approvals', () => true, renderApprovals],
  ['workflows', 'Workflows', () => true, renderWorkflows],
  ['scheduler', 'Scheduler', () => true, renderScheduler],
  ['memory', 'Memory', () => installed('memory'), renderMemory],
  ['knowledge', 'Knowledge', () => installed('knowledge'), renderKnowledge],
  ['documents', 'Documents', () => installed('knowledge'), renderDocuments],
  ['email', 'Email', () => connected('mail'), renderEmail],
  ['calendar', 'Calendar', () => connected('calendar'), renderCalendar],
  ['integrations', 'Integrations', () => true, renderIntegrations],
  ['models', 'Models', () => true, renderModels],
  ['notifications', 'Notifications', () => true, renderNotifications],
  ['devices', 'Devices', () => true, renderDevices],
  ['security', 'Security', () => true, renderSecurity],
  ['audit', 'Audit log', () => true, renderAudit],
  ['backups', 'Backups', () => true, renderBackups],
  ['settings', 'Modules & settings', () => true, renderSettings],
];

function renderNav() {
  const nav = document.getElementById('nav');
  nav.replaceChildren(...SECTIONS.map(([id, label, available]) => {
    const ok = available();
    return el('button', { type: 'button', class: ok ? '' : 'off', 'aria-current': state.section === id ? 'page' : null,
      title: ok ? null : 'Not installed or not connected', onclick: () => show(id) }, label + (ok ? '' : ' (off)'));
  }));
}

async function show(id) {
  state.section = id;
  renderNav();
  const main = document.getElementById('main');
  const [, label, available, render] = SECTIONS.find(s => s[0] === id);
  main.replaceChildren(el('h1', {}, label));
  if (!available()) {
    main.append(card(el('p', {}, 'This feature is not installed or not connected on this server.'),
      el('p', { class: 'muted' }, 'Enable it with "azella modules enable …" or connect the account, then reload.')));
    return;
  }
  try { await render(main); } catch (e) { main.append(errorBox(e)); }
  main.focus();
}

async function renderDashboard(main) {
  const s = state.status = await api('/status');
  const sys = s.system || {};
  const usage = (s.ai && s.ai.usage) || {};
  main.append(el('div', { class: 'grid' },
    stat('Tasks running', (s.tasks || {}).running || 0), stat('Queued', (s.tasks || {}).queued || 0),
    stat('Waiting approval', s.approvals_pending || 0), stat('Scheduled jobs', s.jobs || 0),
    stat('AI cost today', usage.today ? usage.today.cost.toFixed(4) : '—'), stat('AI cost this month', usage.month ? usage.month.cost.toFixed(4) : '—'),
    stat('Memory', sys.memory ? fmtBytes(sys.memory.available) + ' free of ' + fmtBytes(sys.memory.total) : '—'),
    stat('Disk free', sys.disk ? fmtBytes(sys.disk.free) : '—'), stat('Load', sys.load ? sys.load.map(x => x.toFixed(2)).join(' ') : '—')));
  if (s.ai && s.ai.budget_block) main.append(card(el('p', { class: 'warn' }, 'AI limit: ' + s.ai.budget_block)));
  main.append(el('h2', {}, 'Components'), table([['Module', r => r[0]], ['State', r => el('span', { class: r[1].installed ? 'ok' : 'muted' }, r[1].installed ? 'installed' : 'not installed')],
    ['Details', r => Object.entries(r[1]).filter(([k]) => k !== 'installed').map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(', ') || 'none' : v}`).join(' · ')]],
    Object.entries(s.modules || {})));
  const failed = await api('/tasks?status=failed&limit=5');
  main.append(el('h2', {}, 'Recent errors'), table([['Task', r => r.title], ['Error', r => r.error || ''], ['When', r => fmtTime(r.updated_at)]], failed, 'No failed tasks.'));
}

function stat(label, value) { return el('div', { class: 'card stat' }, el('span', { class: 'muted' }, label), el('b', {}, value)); }

async function renderChat(main) {
  const log = el('div', { class: 'chat', 'aria-live': 'polite' });
  const input = el('textarea', { id: 'chat-input', placeholder: 'Ask Azella… e.g. "Remind me tomorrow at 9 to call the bank"' });
  const conv = 'console-' + (sessionStorage.getItem('azella-conv') || (Date.now() + ''));
  sessionStorage.setItem('azella-conv', conv.replace('console-', ''));
  const send = async () => {
    const text = input.value.trim(); if (!text) return;
    input.value = ''; log.append(el('div', { class: 'msg user' }, text));
    const pending = el('div', { class: 'msg bot muted' }, 'Working…'); log.append(pending);
    try {
      let t = await api('/assistant', { method: 'POST', body: { message: text, conversation_id: conv, channel: 'studio', wait: 60 } });
      while (['queued', 'running'].includes(t.status)) { await new Promise(r => setTimeout(r, 1500)); t = await api('/tasks/' + t.id); }
      pending.className = 'msg bot';
      if (t.status === 'waiting_approval') {
        pending.replaceChildren('Waiting for approval: ', ...(t.approvals || []).map(a => el('pre', {}, a.summary)), el('button', { type: 'button', class: 'secondary', onclick: () => show('approvals') }, 'Review approvals'));
      } else pending.textContent = t.result || t.error || t.status;
    } catch (e) { pending.className = 'msg bot error'; pending.textContent = e.message; }
  };
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) send(); });
  main.append(card(log, el('label', { for: 'chat-input' }, 'Message (Ctrl+Enter to send)'), input, el('p', {}, el('button', { type: 'button', onclick: send }, 'Send'))));
}

async function renderTools(main) {
  const tools = await api('/tools');
  main.append(el('p', { class: 'muted' }, 'The assistant plans with these tools. Risky actions always wait for your approval.'),
    table([['Tool', r => r.name], ['Description', r => r.description], ['Risk', r => el('span', { class: 'pill' }, r.risk)],
      ['For you', r => el('span', { class: r.decision === 'allow' ? 'ok' : r.decision === 'approve' ? 'warn' : 'muted' }, r.decision === 'approve' ? 'needs approval' : r.decision === 'deny' ? 'off: ' + r.reason : 'allowed')]], tools));
}

async function renderTasks(main) {
  const rows = await api('/tasks?all=1&limit=100');
  const detail = el('div');
  main.append(table([['Task', r => el('button', { type: 'button', class: 'link', onclick: async () => {
      const t = await api('/tasks/' + r.id);
      detail.replaceChildren(card(el('h2', {}, t.title), el('p', {}, 'Status: ', el('span', { class: statusClass(t.status) }, t.status)),
        t.result ? el('pre', {}, t.result) : null, t.error ? el('p', { class: 'error' }, t.error) : null,
        table([['Time', e => fmtTime(e.ts)], ['Event', e => e.kind], ['Data', e => JSON.stringify(e.data)]], t.events),
        ['queued', 'running', 'waiting_approval'].includes(t.status) ? el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/tasks/' + t.id + '/cancel', { method: 'POST' }); show('tasks'); } }, 'Cancel task') : null));
    } }, r.title)], ['Status', r => el('span', { class: statusClass(r.status) }, r.status)], ['Channel', r => r.channel], ['Created', r => fmtTime(r.created_at)]], rows), detail);
}

async function renderApprovals(main) {
  const rows = await api('/approvals?status=pending');
  main.append(el('p', { class: 'muted' }, 'Each approval covers exactly the action shown. If anything changes, a new approval is requested.'));
  if (!rows.length) { main.append(el('p', { class: 'muted' }, 'No pending approvals.')); }
  for (const a of rows) {
    const decide = async (decision) => { try { await api('/approvals/' + a.id, { method: 'POST', body: { decision, digest: a.digest } }); show('approvals'); } catch (e) { main.append(errorBox(e)); } };
    main.append(card(el('h2', {}, a.tool, ' ', el('span', { class: 'pill' }, a.risk)), el('pre', {}, a.summary),
      el('p', { class: 'muted' }, 'Requested by ', a.principal, ' · expires ', fmtTime(a.expires_at)),
      el('div', { class: 'row' }, el('button', { type: 'button', onclick: () => decide('approve') }, 'Approve this action'),
        el('button', { type: 'button', class: 'danger', onclick: () => decide('reject') }, 'Reject'))));
  }
  const history = await api('/approvals?status=');
  main.append(el('h2', {}, 'History'), table([['Tool', r => r.tool], ['Status', r => el('span', { class: statusClass(r.status) }, r.status)], ['Decided by', r => r.decided_by || '—'], ['Created', r => fmtTime(r.created_at)]], history.slice(0, 50)));
}

async function renderWorkflows(main) {
  const names = await api('/workflows');
  const out = el('div');
  main.append(table([['Workflow', r => r], ['', r => el('button', { type: 'button', class: 'secondary', onclick: async () => {
    out.replaceChildren(el('p', { class: 'muted' }, 'Running ' + r + '…'));
    try { out.replaceChildren(card(el('pre', {}, JSON.stringify(await api('/workflows/' + r + '/run', { method: 'POST' }), null, 2)))); } catch (e) { out.replaceChildren(errorBox(e)); }
  } }, 'Run now')]], names), out);
}

async function renderScheduler(main) {
  const jobs = await api('/scheduler/jobs?all=1');
  main.append(table([['Name', r => r.name], ['Schedule', r => `${r.kind} ${r.spec} (${r.timezone})`], ['Next run', r => fmtTime(r.next_run)],
    ['Last', r => el('span', { class: statusClass(r.last_status) }, r.last_status || '—')], ['Enabled', r => r.enabled ? 'yes' : 'no'],
    ['', r => el('div', { class: 'row' },
      el('button', { type: 'button', class: 'secondary', onclick: async () => { await api(`/scheduler/jobs/${r.id}/run`, { method: 'POST' }); show('scheduler'); } }, 'Run now'),
      el('button', { type: 'button', class: 'secondary', onclick: async () => { await api(`/scheduler/jobs/${r.id}/${r.enabled ? 'disable' : 'enable'}`, { method: 'POST' }); show('scheduler'); } }, r.enabled ? 'Pause' : 'Resume'),
      el('button', { type: 'button', class: 'danger', onclick: async () => { await api(`/scheduler/jobs/${r.id}`, { method: 'DELETE' }); show('scheduler'); } }, 'Delete'))]], jobs));
  const f = { name: el('input', { id: 'j-name', required: true }), kind: el('select', { id: 'j-kind' }, ['cron', 'interval', 'once'].map(k => el('option', { value: k }, k))),
    spec: el('input', { id: 'j-spec', placeholder: '0 8 * * *  |  3600  |  2027-01-15T09:00' }), type: el('select', { id: 'j-type' }, ['reminder', 'assistant', 'workflow'].map(k => el('option', { value: k }, k))),
    text: el('input', { id: 'j-text', placeholder: 'Reminder text, assistant prompt, or workflow name' }) };
  const msg = el('p');
  main.append(el('h2', {}, 'New job'), card(
    el('label', { for: 'j-name' }, 'Name'), f.name, el('div', { class: 'row' }, el('div', {}, el('label', { for: 'j-kind' }, 'Schedule type'), f.kind), el('div', {}, el('label', { for: 'j-spec' }, 'When'), f.spec)),
    el('div', { class: 'row' }, el('div', {}, el('label', { for: 'j-type' }, 'Action'), f.type), el('div', {}, el('label', { for: 'j-text' }, 'Text'), f.text)),
    el('p', {}, el('button', { type: 'button', onclick: async () => {
      const t = f.type.value, action = t === 'reminder' ? { type: t, text: f.text.value } : t === 'assistant' ? { type: t, prompt: f.text.value } : { type: t, name: f.text.value };
      try { await api('/scheduler/jobs', { method: 'POST', body: { name: f.name.value, kind: f.kind.value, spec: f.spec.value, action } }); show('scheduler'); } catch (e) { msg.replaceChildren(errorBox(e)); }
    } }, 'Create')), msg));
}

async function renderMemory(main) {
  const data = await api('/memory');
  const q = el('input', { id: 'm-q', placeholder: 'Search memory' });
  const results = el('div');
  const list = (items) => table([['Kind', r => el('span', { class: 'pill' }, r.kind)], ['Content', r => r.content], ['Updated', r => fmtTime(r.updated_at)],
    ['', r => el('div', { class: 'row' }, el('button', { type: 'button', class: 'secondary', onclick: async () => { const c = prompt('Edit memory', r.content); if (c !== null) { await api('/memory/' + r.id, { method: 'PATCH', body: { content: c } }); show('memory'); } } }, 'Edit'),
      el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/memory/' + r.id, { method: 'DELETE' }); show('memory'); } }, 'Delete'))]], items);
  results.append(list(data.items));
  const add = el('input', { id: 'm-add', placeholder: 'Something to remember (never passwords or keys)' });
  main.append(card(el('p', {}, 'Saving memory is ', el('b', { class: data.enabled ? 'ok' : 'warn' }, data.enabled ? 'on' : 'off'), ' for you. ',
      el('button', { type: 'button', class: 'secondary', onclick: async () => { await api('/memory/settings', { method: 'PUT', body: { enabled: !data.enabled } }); show('memory'); } }, data.enabled ? 'Turn off' : 'Turn on'), ' ',
      el('button', { type: 'button', class: 'secondary', onclick: async () => { const blob = new Blob([JSON.stringify(await api('/memory/export'), null, 2)], { type: 'application/json' }); const a = el('a', { href: URL.createObjectURL(blob), download: 'azella-memory.json' }); a.click(); } }, 'Export JSON')),
    el('div', { class: 'row' }, el('div', {}, el('label', { for: 'm-add' }, 'Add'), add), el('button', { type: 'button', onclick: async () => { try { await api('/memory', { method: 'POST', body: { content: add.value } }); show('memory'); } catch (e) { main.append(errorBox(e)); } } }, 'Save')),
    el('div', { class: 'row' }, el('div', {}, el('label', { for: 'm-q' }, 'Search'), q), el('button', { type: 'button', class: 'secondary', onclick: async () => results.replaceChildren(list(await api('/memory?q=' + encodeURIComponent(q.value)))) }, 'Search'))), results);
}

async function renderKnowledge(main) {
  const ws = await api('/knowledge/workspaces');
  const sources = await api('/knowledge/sources');
  main.append(table([['Workspace', r => r.title + ' (' + r.name + ')'], ['Data class', r => r.data_class], ['Cloud AI', r => r.cloud_ai ? 'allowed' : 'local models only'],
    ['Documents', r => r.documents], ['', r => el('button', { type: 'button', class: 'secondary', onclick: async () => { await api('/knowledge/workspaces/' + r.name, { method: 'PUT', body: { cloud_ai: !r.cloud_ai } }); show('knowledge'); } }, r.cloud_ai ? 'Keep local' : 'Allow cloud AI')]], ws));
  main.append(el('h2', {}, 'Indexed folders'), table([['Workspace', r => r.workspace], ['Folder', r => r.root], ['Files', r => r.include],
    ['', r => el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/knowledge/sources/' + r.id, { method: 'DELETE' }); show('knowledge'); } }, 'Remove')]], sources, 'No folders yet.'));
  const wsSel = el('select', { id: 'k-ws' }, ws.map(w => el('option', { value: w.name }, w.name)));
  const path = el('input', { id: 'k-path', placeholder: '/home/me/Documents/legal (must be inside allowed folders)' });
  const msg = el('div');
  main.append(card(el('div', { class: 'row' }, el('div', {}, el('label', { for: 'k-ws' }, 'Workspace'), wsSel), el('div', {}, el('label', { for: 'k-path' }, 'Folder'), path),
    el('button', { type: 'button', onclick: async () => { try { await api('/knowledge/sources', { method: 'POST', body: { workspace: wsSel.value, path: path.value } }); show('knowledge'); } catch (e) { msg.replaceChildren(errorBox(e)); } } }, 'Add folder'),
    el('button', { type: 'button', class: 'secondary', onclick: async () => { msg.replaceChildren(el('p', { class: 'muted' }, 'Indexing…')); try { msg.replaceChildren(el('pre', {}, JSON.stringify(await api('/knowledge/sync', { method: 'POST', body: {} })))); } catch (e) { msg.replaceChildren(errorBox(e)); } } }, 'Sync now')), msg));
  const q = el('input', { id: 'k-q', placeholder: 'Ask a question about your documents' });
  const answer = el('div');
  main.append(el('h2', {}, 'Ask'), card(el('div', { class: 'row' }, el('div', {}, el('label', { for: 'k-q' }, 'Question'), q),
    el('button', { type: 'button', onclick: async () => { answer.replaceChildren(el('p', { class: 'muted' }, 'Searching…')); try { const r = await api('/knowledge/ask', { method: 'POST', body: { workspace: wsSel.value, question: q.value } });
      answer.replaceChildren(el('pre', {}, r.answer), table([['#', c => c.n], ['Source', c => c.ref + (c.page ? ', p. ' + c.page : '')], ['Quote', c => c.quote]], r.citations), el('p', { class: 'muted' }, 'Model: ' + (r.model || 'none'))); } catch (e) { answer.replaceChildren(errorBox(e)); } } }, 'Ask')), answer));
}

async function renderDocuments(main) {
  const ws = await api('/knowledge/workspaces');
  const sel = el('select', { id: 'd-ws', onchange: () => load() }, ws.map(w => el('option', { value: w.name }, w.name)));
  const file = el('input', { id: 'd-file', type: 'file' });
  const list = el('div');
  const load = async () => list.replaceChildren(table([['Title', r => r.title], ['Status', r => el('span', { class: r.status === 'indexed' ? 'ok' : 'bad' }, r.status + (r.error ? ': ' + r.error : ''))],
    ['Flags', r => [r.ocr ? 'OCR' : '', r.injection ? 'instruction-like text found' : ''].filter(Boolean).join(', ')], ['Source', r => r.ref], ['Indexed', r => fmtTime(r.indexed_at)],
    ['', r => el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/knowledge/documents/' + r.id, { method: 'DELETE' }); load(); } }, 'Remove from index')]], await api('/knowledge/documents?workspace=' + sel.value)));
  main.append(card(el('div', { class: 'row' }, el('div', {}, el('label', { for: 'd-ws' }, 'Workspace'), sel), el('div', {}, el('label', { for: 'd-file' }, 'Upload a document'), file),
    el('button', { type: 'button', onclick: async () => { if (!file.files[0]) return; const fd = new FormData(); fd.append('file', file.files[0]); try { await api('/knowledge/upload?workspace=' + sel.value, { method: 'POST', body: fd }); load(); } catch (e) { list.prepend(errorBox(e)); } } }, 'Upload'))), list);
  await load();
}

async function renderEmail(main) {
  const q = el('input', { id: 'e-q', value: 'is:unread' });
  const out = el('div');
  const load = async () => out.replaceChildren(table([['From', r => r.from], ['Subject', r => r.subject], ['Class', r => el('span', { class: 'pill' }, r.class)], ['Date', r => r.date]], await api('/mail?q=' + encodeURIComponent(q.value))));
  main.append(el('p', { class: 'muted' }, 'Read-only view. Ask the assistant to draft replies; sending always needs approval.'),
    card(el('div', { class: 'row' }, el('div', {}, el('label', { for: 'e-q' }, 'Search'), q), el('button', { type: 'button', onclick: load }, 'Search'))), out);
  await load();
}

async function renderCalendar(main) {
  const r = await api('/calendar?days=7');
  main.append(card(el('pre', {}, r.agenda)), el('p', { class: 'muted' }, 'Creating or changing events through the assistant always needs approval.'));
}

async function renderIntegrations(main) {
  const rows = await api('/integrations');
  main.append(table([['Integration', r => r.name], ['State', r => el('span', { class: r.connected ? 'ok' : 'muted' }, r.connected ? 'connected (' + r.kind + ')' : 'not connected')]], rows),
    card(el('p', {}, 'Connect Google: ', el('code', {}, 'azella-automation connect gmail.read,gmail.drafts,calendar.read')),
      el('p', {}, 'Connect Microsoft 365: ', el('code', {}, 'azella-automation connect outlook.read,outlook.drafts,outlook.calendar.read')),
      el('p', { class: 'muted' }, 'IMAP/SMTP, CalDAV, GitHub and n8n are configured in .env. See docs/integrations.md.')));
}

async function renderModels(main) {
  const s = await api('/models?health=1');
  main.append(table([['Provider', r => r.name], ['Kind', r => r.kind], ['Models', r => r.models.join(', ')], ['Data allowed up to', r => r.max_data_class],
    ['Local', r => r.local ? 'yes' : 'no'], ['Health', r => el('span', { class: r.healthy ? 'ok' : 'bad' }, r.healthy ? 'reachable' : 'unreachable')], ['Cooling down', r => r.cooling_down ? 'yes (' + r.last_error + ')' : 'no']], s.providers, 'No AI providers configured.'));
  main.append(el('h2', {}, 'Routes'), table([['Task', r => r[0]], ['Models in order', r => r[1].join(' → ')]], Object.entries(s.routes)));
  if (s.usage && s.usage.by_model) main.append(el('h2', {}, 'This month'), table([['Model', r => r.provider + ':' + r.model], ['Requests', r => r.requests], ['Tokens in/out', r => r.input_tokens + ' / ' + r.output_tokens], ['Cost', r => (r.cost || 0).toFixed(4)]], s.usage.by_model));
  main.append(el('h2', {}, 'Limits'), el('pre', {}, JSON.stringify(s.limits, null, 2)));
}

async function renderNotifications(main) {
  const rows = await api('/notifications');
  main.append(table([['When', r => fmtTime(r.ts)], ['Title', r => r.title], ['Body', r => el('pre', {}, r.body)], ['Delivery', r => Object.entries(r.delivery).map(([k, v]) => k + ': ' + v).join(', ') || 'stored'],
    ['', r => r.read_at ? 'read' : el('button', { type: 'button', class: 'secondary', onclick: async () => { await api('/notifications/' + r.id + '/read', { method: 'POST' }); show('notifications'); } }, 'Mark read')]], rows));
}

async function renderDevices(main) {
  const rows = await api('/devices');
  main.append(el('p', { class: 'muted' }, 'Nodes from [nodes] in azella.toml. Use a private network such as Tailscale between them.'),
    table([['Node', r => r.name], ['Role', r => r.role], ['URL', r => r.url], ['Modules', r => (r.modules || []).join(', ')], ['Online', r => el('span', { class: r.online ? 'ok' : 'bad' }, r.online ? 'online' : 'offline')]], rows, 'No other nodes configured.'));
}

async function renderSecurity(main) {
  const tokens = await api('/security/tokens');
  const allow = await api('/security/allowlist');
  main.append(el('h2', {}, 'API tokens'), table([['Principal', r => r.principal], ['Scopes', r => r.scopes], ['Workspace', r => r.workspace], ['Label', r => r.label], ['Last used', r => fmtTime(r.last_used_at)],
    ['', r => r.revoked_at ? el('span', { class: 'muted' }, 'revoked') : el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/security/tokens/' + r.id, { method: 'DELETE' }); show('security'); } }, 'Revoke')]], tokens));
  const p = el('input', { id: 's-p', placeholder: 'service:telegram-bot' }), sc = el('input', { id: 's-s', value: 'assistant,tasks,approvals,memory,delegate' }), w = el('input', { id: 's-w', value: 'personal' });
  const out = el('div');
  main.append(card(el('h2', {}, 'New service token'), el('div', { class: 'row' }, el('div', {}, el('label', { for: 's-p' }, 'Principal'), p), el('div', {}, el('label', { for: 's-s' }, 'Scopes'), sc), el('div', {}, el('label', { for: 's-w' }, 'Workspace'), w),
    el('button', { type: 'button', onclick: async () => { try { const t = await api('/security/tokens', { method: 'POST', body: { principal: p.value, scopes: sc.value.split(',').map(x => x.trim()).filter(Boolean), workspace: w.value } }); out.replaceChildren(el('p', {}, 'Copy now, it will not be shown again:'), el('pre', {}, t.token)); } catch (e) { out.replaceChildren(errorBox(e)); } } }, 'Issue')), out,
    el('p', { class: 'muted' }, 'A bot token with workspace "public" never reaches your personal documents or memory.')));
  main.append(el('h2', {}, 'Allowed bot users'), table([['User', r => r.principal], ['Workspace', r => r.workspace], ['Scopes', r => r.scopes],
    ['', r => el('button', { type: 'button', class: 'danger', onclick: async () => { await api('/security/allowlist/' + encodeURIComponent(r.principal), { method: 'DELETE' }); show('security'); } }, 'Remove')]], allow, 'Only owners can use the assistant through bots.'));
}

async function renderAudit(main) {
  const v = await api('/audit/verify');
  main.append(el('p', {}, 'Integrity: ', el('b', { class: v.ok ? 'ok' : 'bad' }, v.ok ? 'chain verified' : 'broken at entry ' + v.first_bad_entry)));
  main.append(table([['When', r => fmtTime(r.ts)], ['Actor', r => r.actor], ['Action', r => r.action], ['Target', r => r.target], ['Outcome', r => el('span', { class: statusClass(r.outcome) }, r.outcome)]], await api('/audit?limit=200')));
}

async function renderBackups(main) {
  const rows = await api('/backups');
  const out = el('div');
  main.append(card(el('button', { type: 'button', onclick: async () => { out.replaceChildren(el('p', { class: 'muted' }, 'Creating backup…')); try { await api('/backups', { method: 'POST' }); show('backups'); } catch (e) { out.replaceChildren(errorBox(e)); } } }, 'Create backup now'), out,
    el('p', { class: 'muted' }, 'Restore with "azella restore <file>" on the server; the current state is saved first.')),
    table([['File', r => r.name], ['Size', r => fmtBytes(r.size)], ['Created', r => fmtTime(r.created)]], rows, 'No backups yet.'));
}

async function renderSettings(main) {
  const m = await api('/modules');
  main.append(el('h2', {}, 'Installed packages'), table([['Package', r => r[0]], ['Version', r => r[1] || el('span', { class: 'muted' }, 'not installed')]], Object.entries(m.packages)),
    el('h2', {}, 'Enabled modules'), el('pre', {}, (m.enabled || ['all installed']).join(', ')),
    el('p', { class: 'muted' }, 'Change modules with "azella modules enable|disable NAME" and restart. Edit providers, routes and policies in config/azella.toml, then run "azella config validate".'));
}

async function start() {
  try {
    state.status = await api('/status');
    if (!state.status.principal.owner) throw new Error('This console needs an owner token.');
    document.getElementById('login').classList.add('hidden');
    document.getElementById('app').classList.remove('hidden');
    document.getElementById('logout').classList.remove('hidden');
    document.getElementById('who').textContent = state.status.principal.id + ' · ' + state.status.instance;
    show('dashboard');
  } catch (e) {
    sessionStorage.removeItem('azella-token');
    document.getElementById('login-error').textContent = e.message;
  }
}

document.getElementById('login-form').addEventListener('submit', (e) => {
  e.preventDefault();
  state.token = document.getElementById('token').value.trim();
  sessionStorage.setItem('azella-token', state.token);
  start();
});
document.getElementById('logout').addEventListener('click', () => { sessionStorage.clear(); location.reload(); });
if (state.token) start();
