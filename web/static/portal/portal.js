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
    for (const s of ['signin', 'enroll', 'home']) $(s).hidden = s !== id;
  }
  function error(text) { $('error').textContent = text || ''; $('error').hidden = !text; }
  function detail(r, fallback) { return (r.data && typeof r.data.detail === 'string') ? r.data.detail : fallback; }

  function signedIn(user) {
    $('who').textContent = 'Signed in as ' + (user.display_name || user.username);
    $('who').hidden = false; $('signout').hidden = false;
    $('home-text').textContent = 'No data has been released to you yet.';
    show('home');
  }
  function signedOut() {
    $('who').hidden = true; $('signout').hidden = true; show('signin');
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
      signedIn(r.data.user);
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
      signedIn(r.data.user);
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
    const params = new URLSearchParams(location.search);
    const token = params.get('enroll');
    if (token) {
      history.replaceState(null, '', location.pathname);           // the link's token does not stay in the address bar or history
      await startEnroll(token);
      return;
    }
    const res = await fetch('/portal/api/me', { credentials: 'same-origin' });
    if (res.ok) { const d = await res.json(); signedIn(d.user); } else signedOut();
  }

  document.addEventListener('DOMContentLoaded', init);
})();
