// The supplier portal page (web/portal.py). Plain JS, no framework, nothing inline: the portal's CSP allows scripts from this
// origin only and no eval. Every value from the server is written with textContent, never as HTML.
'use strict';

(function () {
  const $ = (id) => document.getElementById(id);
  const state = { enrollToken: null };

  function b64uToBuf(str) {
    const b = atob(str.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(str.length / 4) * 4, '='));
    const u = new Uint8Array(b.length);
    for (let i = 0; i < b.length; i++) u[i] = b.charCodeAt(i);
    return u.buffer;
  }
  function bufToB64u(buf) {
    const u = new Uint8Array(buf); let s = '';
    for (const c of u) s += String.fromCharCode(c);
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  async function pkCreate(pk) {
    const o = Object.assign({}, pk, { challenge: b64uToBuf(pk.challenge), user: Object.assign({}, pk.user, { id: b64uToBuf(pk.user.id) }),
      excludeCredentials: (pk.excludeCredentials || []).map((c) => Object.assign({}, c, { id: b64uToBuf(c.id) })) });
    const cred = await navigator.credentials.create({ publicKey: o });
    return { id: cred.id, rawId: bufToB64u(cred.rawId), type: cred.type, clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: { clientDataJSON: bufToB64u(cred.response.clientDataJSON), attestationObject: bufToB64u(cred.response.attestationObject),
        transports: cred.response.getTransports ? cred.response.getTransports() : [] } };
  }
  async function pkGet(pk) {
    const o = Object.assign({}, pk, { challenge: b64uToBuf(pk.challenge), allowCredentials: (pk.allowCredentials || []).map((c) => Object.assign({}, c, { id: b64uToBuf(c.id) })) });
    const cred = await navigator.credentials.get({ publicKey: o });
    return { id: cred.id, rawId: bufToB64u(cred.rawId), type: cred.type, clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: { clientDataJSON: bufToB64u(cred.response.clientDataJSON), authenticatorData: bufToB64u(cred.response.authenticatorData),
        signature: bufToB64u(cred.response.signature), userHandle: cred.response.userHandle ? bufToB64u(cred.response.userHandle) : null } };
  }
  function pkError(e) {
    if (e && e.name === 'NotAllowedError') return 'The passkey prompt was cancelled or timed out.';
    if (e && e.name === 'InvalidStateError') return 'This authenticator is already registered.';
    return 'Passkey error: ' + ((e && e.message) || e);
  }
  async function post(url, body) {
    const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}), credentials: 'same-origin' });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }
  function show(id) {
    for (const s of ['signin', 'enroll', 'home', 'app']) $(s).hidden = s !== id;
  }
  function error(text) { $('error').textContent = text || ''; $('error').hidden = !text; }
  function detail(r, fallback) { return (r.data && typeof r.data.detail === 'string') ? r.data.detail : fallback; }

  function signedIn(user, organisation) {
    $('who').textContent = 'Signed in as ' + (user.display_name || user.username);
    $('who').hidden = false; $('signout').hidden = false;
    if (organisation) { $('org').textContent = organisation; $('org').hidden = false; }
    loadApps();
  }
  function signedOut() {
    $('who').hidden = true; $('signout').hidden = true; $('org').hidden = true; show('signin');
  }

  // ---------------- the viewer: released apps, pages, parameters, widgets ----------------
  const view = { app: null, page: null, values: {}, charts: [] };

  // Epoch seconds as a local ISO date and time (2026-11-30 18:18:43), never in a locale's format.
  function isoTime(t) {
    const d = new Date(Number(t) * 1000), p = (n) => String(n).padStart(2, '0');
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function el(tag, attrs, text) {
    const e = document.createElement(tag);
    if (attrs) for (const [k, v] of Object.entries(attrs)) { if (k === 'class') e.className = v; else e.setAttribute(k, v); }
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  async function getJson(url) {
    const res = await fetch(url, { credentials: 'same-origin' });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  async function loadApps() {
    error('');
    const r = await getJson('/portal/api/apps');
    if (r.status === 401) { signedOut(); return; }
    if (!r.ok) error(detail(r, 'The list could not be loaded. Try again in a few minutes.'));
    const list = $('app-list'); clear(list);
    const apps = (r.data && r.data.apps) || [];
    $('home-text').textContent = !r.ok ? '' : apps.length ? 'Choose what you want to look at.' : 'No data has been released to you yet.';
    for (const a of apps) {
      const li = el('li'); const b = el('button', { type: 'button', 'data-app': a.id });
      b.appendChild(el('span', { class: 'name' }, a.name)); b.appendChild(el('span', { class: 'muted' }, a.description || ''));
      b.addEventListener('click', () => openApp(a.id));
      li.appendChild(b); list.appendChild(li);
    }
    show('home');
  }

  // The app's colours (web/dashboard_style.py); only a #rrggbb value is used.
  function appAccent() {
    const a = view.app && view.app.style && view.app.style.accent;
    return typeof a === 'string' && /^#[0-9a-fA-F]{6}$/.test(a) ? a.toLowerCase() : '#6366f1';
  }

  async function openApp(id) {
    error('');
    const r = await getJson('/portal/api/apps/' + encodeURIComponent(id));
    if (!r.ok) { error(detail(r, 'This app is not available.')); loadApps(); return; }
    view.app = r.data.app; view.values = {};
    for (const p of view.app.parameters || []) view.values[p.id] = (p.default === null || p.default === undefined) ? '' : String(p.default);
    view.page = (view.app.pages[0] || {}).id || null;
    $('app-title').textContent = view.app.name; $('app-desc').textContent = view.app.description || '';
    renderPages(); renderParams(); show('app'); renderWidgets();
  }

  function renderPages() {
    const nav = $('pages'); clear(nav);
    for (const p of view.app.pages || []) {
      const b = el('button', { type: 'button', 'data-page': p.id, class: p.id === view.page ? 'active' : '' }, p.title || p.id);
      b.addEventListener('click', () => { view.page = p.id; renderPages(); renderWidgets(); });
      nav.appendChild(b);
    }
  }

  function renderParams() {
    const form = $('params'); clear(form);
    for (const p of view.app.parameters || []) {
      const label = el('label', null, p.label || p.id);
      let input;
      if (p.type === 'select') {
        input = el('select', { 'data-param': p.id });
        if (!p.required) input.appendChild(el('option', { value: '' }, 'All'));
        for (const o of p.options || []) input.appendChild(el('option', { value: o }, o));
      } else {
        input = el('input', { 'data-param': p.id, type: p.type === 'number' ? 'number' : (p.type === 'date' ? 'date' : 'text') });
      }
      input.value = view.values[p.id] || '';
      input.addEventListener('change', () => { view.values[p.id] = input.value; renderWidgets(); });
      label.appendChild(input); form.appendChild(label);
    }
    form.hidden = !(view.app.parameters || []).length;
  }

  function paramValues() {
    const out = {};
    for (const [k, v] of Object.entries(view.values)) if (v !== '') out[k] = v;
    return out;
  }

  function renderWidgets() {
    for (const c of view.charts) { try { c.destroy(); } catch (e) { /* already gone */ } }
    view.charts = [];
    const box = $('widgets'); clear(box);
    for (const w of view.app.widgets || []) {
      if (w.page && view.page && w.page !== view.page) continue;
      const span = /col-span-(\d)/.exec(w.width || '');
      const card = el('div', { class: 'widget w-' + (span ? span[1] : (w.type === 'table' || w.type === 'text' ? '4' : '2')), 'data-widget': w.id });
      card.appendChild(el('h2', null, w.title || ''));
      box.appendChild(card);
      if (w.type === 'text') { card.appendChild(textBlock(w.markdown || '')); continue; }
      const body = el('div', null, 'Loading…'); card.appendChild(body);
      loadWidget(w, card, body);
    }
  }

  async function loadWidget(w, card, body) {
    const appId = view.app.id;
    const res = await fetch('/portal/api/apps/' + encodeURIComponent(appId) + '/widgets/' + encodeURIComponent(w.id) + '/query',
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ params: paramValues() }), credentials: 'same-origin' });
    const data = await res.json().catch(() => ({}));
    if (!view.app || view.app.id !== appId) return;
    clear(body);
    if (!res.ok) { body.appendChild(el('div', { class: 'err' }, detail({ data }, 'Could not load this widget.'))); return; }
    const cols = (data.columns || []).map((c) => c.name);
    const rows = data.rows || [];
    if (w.type === 'kpi') {
      const v = rows.length && cols.length ? rows[0][cols[0]] : '';
      body.appendChild(el('div', { class: 'kpi' }, (v === null || v === undefined ? '–' : String(v)) + (w.unit ? ' ' + w.unit : '')));
    } else if ((w.type === 'bar' || w.type === 'line') && window.Chart && cols.length >= 2) {
      const x = w.x_col && cols.includes(w.x_col) ? w.x_col : cols[0];
      const y = w.y_col && cols.includes(w.y_col) ? w.y_col : cols[1];
      const holder = el('div', { class: 'chart' }); const canvas = el('canvas'); holder.appendChild(canvas); body.appendChild(holder);
      const accent = appAccent();
      view.charts.push(new window.Chart(canvas, { type: w.type, data: { labels: rows.map((r) => String(r[x])), datasets: [{ label: y, data: rows.map((r) => Number(r[y])),
        backgroundColor: accent, borderColor: accent }] },
        options: { responsive: true, maintainAspectRatio: false, animation: false, plugins: { legend: { display: false } } } }));
    } else {
      const wrap = el('div', { class: 'tbl' }); const t = el('table'); const head = el('tr');
      for (const c of cols) head.appendChild(el('th', null, c));
      const thead = el('thead'); thead.appendChild(head); t.appendChild(thead);
      const tb = el('tbody');
      for (const r of rows) { const tr = el('tr'); for (const c of cols) tr.appendChild(el('td', null, r[c] === null || r[c] === undefined ? '' : String(r[c]))); tb.appendChild(tr); }
      t.appendChild(tb); wrap.appendChild(t); body.appendChild(wrap);
      if (data.truncated) body.appendChild(el('div', { class: 'muted' }, 'Showing the first ' + rows.length + ' rows.'));
    }
    if (data.as_of) body.appendChild(el('div', { class: 'asof', 'data-asof': '1' }, 'Data as of ' + isoTime(data.as_of)));
    if (w.downloadable) {
      const tools = el('div', { class: 'tools' });
      for (const fmt of ['csv', 'xlsx', 'parquet']) {
        const b = el('button', { type: 'button', 'data-download': fmt }, 'Download ' + fmt.toUpperCase());
        b.addEventListener('click', () => {
          const url = '/portal/api/apps/' + encodeURIComponent(appId) + '/widgets/' + encodeURIComponent(w.id) + '/export?format=' + fmt +
            '&params=' + encodeURIComponent(JSON.stringify(paramValues()));
          const a = el('a', { href: url, download: '' }); document.body.appendChild(a); a.click(); a.remove();
        });
        tools.appendChild(b);
      }
      body.appendChild(tools);
    }
  }

  // The studio's escaped text renderer, rebuilt with DOM nodes: headings (#), lists (-), **bold**, `code`, [text](https://...).
  function inline(parent, text) {
    const re = /\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;
    let last = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      if (m[1] !== undefined) parent.appendChild(el('strong', null, m[1]));
      else if (m[2] !== undefined) parent.appendChild(el('code', null, m[2]));
      else { const a = el('a', { href: m[4], target: '_blank', rel: 'noopener noreferrer' }, m[3]); parent.appendChild(a); }
      last = re.lastIndex;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }
  function textBlock(md) {
    const box = el('div', { class: 'text-block' });
    let list = null;
    for (const line of String(md || '').split('\n')) {
      const li = /^\s*[-*]\s+(.*)$/.exec(line);
      if (li) { if (!list) { list = el('ul'); box.appendChild(list); } const item = el('li'); inline(item, li[1]); list.appendChild(item); continue; }
      list = null;
      const h = /^(#{1,3})\s+(.*)$/.exec(line);
      if (h) { const d = el('div', { class: 'h' }); inline(d, h[2]); box.appendChild(d); } else if (line.trim()) { const p = el('p'); inline(p, line); box.appendChild(p); }
    }
    return box;
  }

  async function signIn() {
    error(''); $('signin-btn').disabled = true;
    try {
      const o = await post('/portal/api/auth/passkey/options');
      if (!o.ok) { error(detail(o, 'Could not start the sign-in.')); return; }
      let cred;
      try { cred = await pkGet(o.data.options); } catch (e) { error(pkError(e)); return; }
      const r = await post('/portal/api/auth/passkey/login', { challenge_id: o.data.challenge_id, credential: cred });
      if (!r.ok) { error(detail(r, 'This passkey cannot be used to sign in here.')); return; }
      const me = await getJson('/portal/api/me');
      signedIn(r.data.user, me.ok ? me.data.organisation : '');
    } finally { $('signin-btn').disabled = false; }
  }

  async function startEnroll(token) {
    state.enrollToken = token;
    const o = await post('/portal/api/auth/enroll/options', { token });
    if (!o.ok) { error(detail(o, 'This enrolment link is not valid.')); signedOut(); return; }
    state.enrollOptions = o.data;
    $('enroll-for').textContent = 'For ' + (o.data.display_name || o.data.username) + '.';
    show('enroll');
  }

  async function finishEnroll() {
    error(''); $('enroll-btn').disabled = true;
    try {
      let cred;
      try { cred = await pkCreate(state.enrollOptions.options); } catch (e) { error(pkError(e)); return; }
      const r = await post('/portal/api/auth/enroll/verify', { token: state.enrollToken, challenge_id: state.enrollOptions.challenge_id, credential: cred, name: $('enroll-name').value });
      if (!r.ok) {
        error(detail(r, 'The passkey could not be registered.'));
        const again = await post('/portal/api/auth/enroll/options', { token: state.enrollToken });   // a new challenge for the next attempt
        if (again.ok) state.enrollOptions = again.data;
        return;
      }
      state.enrollToken = null;
      const me = await getJson('/portal/api/me');
      signedIn(r.data.user, me.ok ? me.data.organisation : '');
    } finally { $('enroll-btn').disabled = false; }
  }

  async function signOut() {
    await post('/portal/api/auth/logout');
    signedOut();
  }

  async function init() {
    $('signin-btn').addEventListener('click', signIn);
    $('enroll-btn').addEventListener('click', finishEnroll);
    $('signout').addEventListener('click', signOut);
    $('back').addEventListener('click', () => { view.app = null; loadApps(); });
    const params = new URLSearchParams(location.search);
    const token = params.get('enroll');
    if (token) {
      history.replaceState(null, '', location.pathname);           // the link's token does not stay in the address bar or history
      await startEnroll(token);
      return;
    }
    const res = await fetch('/portal/api/me', { credentials: 'same-origin' });
    if (res.ok) { const d = await res.json(); signedIn(d.user, d.organisation); return; }
    signedOut();
    if (res.status === 503) { const d = await res.json().catch(() => ({})); error(detail({ data: d }, 'The portal is being updated. Try again in a few minutes.')); }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
