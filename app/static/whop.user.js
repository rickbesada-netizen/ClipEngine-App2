// ==UserScript==
// @name         Clip Engine: fill Whop drafts
// @namespace    clipengine
// @version      1.5
// @updateURL    https://raw.githubusercontent.com/rickbesada-netizen/ClipEngine-App2/main/app/static/whop.user.js
// @downloadURL  https://raw.githubusercontent.com/rickbesada-netizen/ClipEngine-App2/main/app/static/whop.user.js
// @description  Fills the Whop "Submit a draft" form from Clip Engine: account, clip file and caption. You press Submit, or let it submit them one by one.
// @match        https://contentrewards.com/*
// @match        https://www.contentrewards.com/*
// @match        https://whop.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==
(function () {
  'use strict';
  let CE = /^\d+$/.test('__PORT__') ? 'http://127.0.0.1:__PORT__' : 'http://127.0.0.1:5050';  // installed from GitHub: finds the port itself
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const ping = base => new Promise(ok => GM_xmlhttpRequest({ method: 'GET', url: base + '/api/build', timeout: 1500,
    onload: r => ok(r.status === 200), onerror: () => ok(false), ontimeout: () => ok(false) }));
  async function findCE() {  // Clip Engine moves to 5051... if 5050 was busy when it started
    if (await ping(CE)) return true;
    for (let p = 5050; p < 5060; p++) { const b = 'http://127.0.0.1:' + p; if (b !== CE && await ping(b)) { CE = b; return true; } }
    return false;
  }
  const gm = (url, opt = {}) => new Promise((ok, bad) => GM_xmlhttpRequest({
    method: opt.method || 'GET', url: CE + url, responseType: opt.blob ? 'blob' : 'text', timeout: opt.timeout || 600000,
    headers: opt.body ? { 'Content-Type': 'application/json' } : {}, data: opt.body ? JSON.stringify(opt.body) : undefined,
    onload: r => (r.status >= 200 && r.status < 300) ? ok(opt.blob ? r.response : JSON.parse(r.responseText || '{}')) : bad(new Error('Clip Engine said ' + r.status)),
    onerror: () => bad(new Error('Clip Engine is not running on this computer')), ontimeout: () => bad(new Error('Clip Engine took too long')),
  }));
  const campaignId = () => (location.pathname.match(/\/c\/campaigns\/([\w-]+)/) || [])[1] || '';
  const visible = e => e && e.offsetParent !== null;
  const byText = (root, sel, rx) => [...root.querySelectorAll(sel)].filter(visible).find(e => rx.test((e.innerText || e.textContent || '').trim()));

  function dialog() {
    // Whop's "Submit a draft" form: the pop-up itself, never the page behind it
    const pops = [...document.querySelectorAll('dialog[open],[role=dialog],[aria-modal=true]')]
      .filter(e => visible(e) && /Submit a draft to/.test(e.innerText || '') && e.querySelector('input[type=file]'));
    if (pops.length) return pops[pops.length - 1];
    const hd = byText(document, 'div,h1,h2,h3,p,span', /^Submit a draft to\b/);
    if (!hd) return null;
    let d = hd;
    for (let i = 0; i < 10 && d.parentElement && d.parentElement !== document.body; i++) {
      d = d.parentElement; if (d.querySelector('input[type=file]') && d.querySelector('textarea')) return d;
    }
    return null;
  }
  let OPENER = null;  // the page button that opened the form last time
  async function openDialog() {
    if (dialog()) return dialog();
    const cands = [...document.querySelectorAll('button,a,[role=button]')]
      .filter(e => visible(e) && !box.contains(e) && /\bsubmit\b/i.test(e.innerText || '') && (e.innerText || '').length < 40)
      .sort((a, b) => (b === OPENER) - (a === OPENER) || /draft|clip/i.test(b.innerText) - /draft|clip/i.test(a.innerText));
    for (const b of cands) {
      step('Opening Whop\'s form…');
      b.click();
      for (let i = 0; i < 16 && !dialog(); i++) await wait(250);
      if (dialog()) { OPENER = b; return dialog(); }
    }
    throw new Error("Couldn't open Whop's draft form. Open it once yourself (press Whop's Submit button), then press Submit all for me again.");
  }
  function setValue(el, v) {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function submitBtn(d) {
    if (!d) return null;
    const bs = [...d.querySelectorAll('button')].filter(b => visible(b) && /submit draft/i.test(b.innerText || ''));
    return bs[bs.length - 1] || null;
  }
  const enabled = b => b && !b.disabled && b.getAttribute('aria-disabled') !== 'true';

  // ---- panel
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;left:14px;bottom:14px;z-index:2147483647;background:#fff;border:2px solid #111;border-radius:10px;padding:10px 12px;font:14px/1.4 system-ui;box-shadow:0 6px 24px rgba(0,0,0,.25);max-width:340px;color:#111';
  box.innerHTML = '<div style="font-weight:800;margin-bottom:4px"><span style="background:#f2c200;padding:0 4px">CLIP</span> ENGINE drafts</div>' +
    '<div id="ce-st" style="margin-bottom:4px">Checking Clip Engine…</div>' +
    '<div id="ce-step" style="margin-bottom:6px;font:700 15px system-ui;color:#b35c00"></div>' +
    '<div id="ce-log" style="max-height:110px;overflow:auto;font-size:12px;margin-bottom:6px"></div>' +
    '<div style="display:flex;gap:6px;flex-wrap:wrap"><button id="ce-fill">Fill next draft</button><button id="ce-auto">Submit all for me</button><button id="ce-stop" hidden>Stop</button><button id="ce-hide">×</button></div>' +
    '<label style="display:block;margin-top:6px;font-size:12px">Up to <input id="ce-max" type="number" value="20" min="1" max="200" style="width:52px"> drafts, <input id="ce-gap" type="number" value="10" min="5" max="120" style="width:46px"> s apart</label>';
  [...box.querySelectorAll('button')].forEach(b => { b.style.cssText = 'font:700 13px system-ui;padding:5px 9px;border:2px solid #111;border-radius:6px;background:#fff;cursor:pointer'; });
  box.querySelector('#ce-auto').style.background = '#f2c200';
  const st = t => { box.querySelector('#ce-st').textContent = t; };
  const step = t => { box.querySelector('#ce-step').textContent = t || ''; };
  const log = t => { const l = box.querySelector('#ce-log'); const d = document.createElement('div');
    d.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) + '  ' + t; l.prepend(d); };
  async function countdown(label, secs) {  // shows "label 5 s", "4 s"... so you can see what's next
    for (let s = Math.ceil(secs); s > 0 && (RUN || label.startsWith('Pressing')); s--) { step(label + ' ' + s + ' s'); await wait(1000); }
    step('');
  }
  let RUN = false, SKIP = [], PENDING = null;

  async function status() {
    if (!campaignId()) { box.hidden = true; return; }
    box.hidden = false;
    if (!(await findCE())) { st('Clip Engine isn\'t running on this computer. Open it, then reload this page.'); return; }
    try { const n = await gm('/api/whop/next?cr=' + campaignId());
      if (n.unmatched) { st(n.error); return; }
      st(n.done ? 'No clips left to submit for ' + n.campaign + '.' : n.left + ' clip' + (n.left === 1 ? '' : 's') + ' ready from Clip Engine campaign "' + n.campaign + '".'); }
    catch (e) { st(e.message + '. Open Clip Engine, then reload this page.'); }
  }

  async function fillOne() {
    const d = await openDialog();
    const n = await gm('/api/whop/next?cr=' + campaignId() + '&skip=' + SKIP.join(','));
    if (n.unmatched) throw new Error(n.error);
    if (n.done) { st('All done: no clips left for ' + n.campaign + '.'); return null; }
    st('Clip ' + n.n + ': ' + n.name + '. Picking the account…');
    if (n.account) {
      const norm = t => String(t || '').toLowerCase().replace(/[^a-z0-9]/g, '');
      const want = norm(n.account);
      const acc = [...d.querySelectorAll('label,button,[role=radio],div')].filter(visible)
        .find(e => { const first = norm((e.innerText || '').split('\n')[0]); return first && (first === want || first === want.replace(/^@/, '')); });
      if (acc) { const clickable = acc.closest('label,button,[role=radio]') || acc; clickable.click(); await wait(300); }
      else st('Couldn\'t find the account ' + n.account + ' in the list: pick it yourself.');
    }
    st('Clip ' + n.n + ': attaching the video…');
    const blob = await gm(n.file, { blob: true });
    const file = new File([blob], n.name, { type: 'video/mp4' });
    const input = d.querySelector('input[type=file]');
    const dt = new DataTransfer(); dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event('input', { bubbles: true })); input.dispatchEvent(new Event('change', { bubbles: true }));
    const ta = d.querySelector('textarea');
    if (ta) setValue(ta, n.caption);
    st('Clip ' + n.n + ': ' + n.name);
    const t0 = Date.now();
    for (let i = 0; i < 1200; i++) { if (enabled(submitBtn(dialog() || d))) break; step('Uploading the video to Whop… ' + Math.round((Date.now() - t0) / 1000) + ' s'); await wait(500); }
    step('');
    if (!enabled(submitBtn(dialog() || d))) throw new Error("Whop's Submit button never became ready");
    PENDING = n;
    st('Clip ' + n.n + ' is filled in' + (RUN ? '.' : ': check it, then press "Submit draft for review", or press Submit all for me.'));
    return n;
  }

  async function markWhenClosed(n) {
    for (let i = 0; i < 240 && dialog(); i++) await wait(500);
    if (dialog()) return false;
    await gm('/api/whop/mark', { method: 'POST', body: { ids: [n.id], done: true } });
    PENDING = null;
    return true;
  }

  // when you press Whop's own Submit button, remember that clip as submitted
  document.addEventListener('click', e => {
    const b = e.target.closest && e.target.closest('button');
    if (b && PENDING && !RUN && /submit draft/i.test(b.innerText || '')) {
      const n = PENDING; markWhenClosed(n).then(ok => ok && (st('Clip ' + n.n + ' submitted. Press Fill next draft for the next one.'), status()));
    }
  }, true);

  box.querySelector('#ce-fill').onclick = async () => { try { await fillOne(); } catch (e) { st(e.message); } };
  box.querySelector('#ce-hide').onclick = () => { box.hidden = true; };
  box.querySelector('#ce-stop').onclick = () => { RUN = false; st('Stopping…'); step(''); };
  box.querySelector('#ce-auto').onclick = async () => {
    const max = +box.querySelector('#ce-max').value || 20, gap = Math.max(5, +box.querySelector('#ce-gap').value || 12);
    RUN = true; box.querySelector('#ce-stop').hidden = false; box.querySelector('#ce-auto').disabled = true; let done = 0;
    log('Started: up to ' + max + ' drafts, about ' + gap + ' s apart');
    try {
      while (RUN && done < max) {
        st('Draft ' + (done + 1) + ' of up to ' + max);
        step('Opening Whop\'s form…');
        const n = await fillOne(); if (!n) break;
        st('Draft ' + (done + 1) + ' of up to ' + max + ': clip ' + n.n + ', ' + n.name);
        await countdown('Pressing Submit in', 3);
        if (!RUN) { log('Stopped before submitting clip ' + n.n); break; }
        const b = submitBtn(dialog());
        if (!enabled(b)) { log('Couldn\'t find Whop\'s Submit button for clip ' + n.n); st('Couldn\'t find Whop\'s orange Submit button. Stopped: press it yourself, or send a screenshot.'); break; }
        b.click();
        const t0 = Date.now(); let closed = false;
        for (let i = 0; i < 240; i++) { if (!dialog()) { closed = true; break; } step('Waiting for Whop to accept it… ' + Math.round((Date.now() - t0) / 1000) + ' s'); await wait(500); }
        step('');
        if (!closed) { SKIP.push(n.id); log('✗ Clip ' + n.n + ': Whop kept the form open'); st('Whop didn\'t accept clip ' + n.n + ' (the form stayed open). Stopped so you can look.'); break; }
        await gm('/api/whop/mark', { method: 'POST', body: { ids: [n.id], done: true } }); PENDING = null;
        done++; log('✓ Submitted clip ' + n.n + ': ' + n.name);
        if (done < max && RUN) await countdown('Next draft in', gap + Math.random() * gap * 0.5);
      }
      if (RUN) { st('Done: ' + done + ' draft' + (done === 1 ? '' : 's') + ' submitted.'); log('Finished: ' + done + ' submitted'); }
      else log('Stopped after ' + done);
    } catch (e) { st(e.message); log('✗ ' + e.message); }
    RUN = false; step(''); box.querySelector('#ce-stop').hidden = true; box.querySelector('#ce-auto').disabled = false; setTimeout(status, 1500);
  };

  document.body.append(box);
  setInterval(() => {  // Whop's draft form sits in the browser's top layer: move the box inside it so it stays visible
    const host = document.querySelector('dialog[open]') || document.querySelector('[role=dialog][aria-modal=true]') || document.body;
    if (box.parentElement !== host) host.append(box);
  }, 700);
  status();
  let last = location.href; setInterval(() => { if (location.href !== last) { last = location.href; status(); } }, 1500);
})();
