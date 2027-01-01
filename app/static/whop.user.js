// ==UserScript==
// @name         Clip Engine: fill Whop drafts
// @namespace    clipengine
// @version      1.2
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
  let CE = 'http://127.0.0.1:__PORT__';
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
    const hd = byText(document, 'div,h1,h2,h3,p,span', /^Submit a draft to\b/);
    if (!hd) return null;
    let d = hd; for (let i = 0; i < 8 && d.parentElement; i++) { d = d.parentElement; if (d.querySelector('input[type=file]') && d.querySelector('textarea')) return d; }
    return null;
  }
  async function openDialog() {
    if (dialog()) return dialog();
    const b = byText(document, 'button,a', /^(submit (a )?(draft|clip)|submit for review|submit)$/i);
    if (!b) throw new Error('Open the campaign page and press its Submit button once, then try again');
    b.click();
    for (let i = 0; i < 40 && !dialog(); i++) await wait(250);
    if (!dialog()) throw new Error("The draft form didn't open");
    return dialog();
  }
  function setValue(el, v) {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function submitBtn(d) { return byText(d, 'button', /submit draft/i); }
  const enabled = b => b && !b.disabled && b.getAttribute('aria-disabled') !== 'true';

  // ---- panel
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;left:14px;bottom:14px;z-index:2147483647;background:#fff;border:2px solid #111;border-radius:10px;padding:10px 12px;font:14px/1.4 system-ui;box-shadow:0 6px 24px rgba(0,0,0,.25);max-width:340px;color:#111';
  box.innerHTML = '<div style="font-weight:800;margin-bottom:4px"><span style="background:#f2c200;padding:0 4px">CLIP</span> ENGINE drafts</div>' +
    '<div id="ce-st" style="margin-bottom:6px">Checking Clip Engine…</div>' +
    '<div style="display:flex;gap:6px;flex-wrap:wrap"><button id="ce-fill">Fill next draft</button><button id="ce-auto">Submit all for me</button><button id="ce-stop" hidden>Stop</button><button id="ce-hide">×</button></div>' +
    '<label style="display:block;margin-top:6px;font-size:12px">Up to <input id="ce-max" type="number" value="20" min="1" max="200" style="width:52px"> drafts, <input id="ce-gap" type="number" value="12" min="5" max="120" style="width:46px"> s apart</label>';
  [...box.querySelectorAll('button')].forEach(b => { b.style.cssText = 'font:700 13px system-ui;padding:5px 9px;border:2px solid #111;border-radius:6px;background:#fff;cursor:pointer'; });
  box.querySelector('#ce-auto').style.background = '#f2c200';
  const st = t => { box.querySelector('#ce-st').textContent = t; };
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
    st('Clip ' + n.n + ': uploading to Whop…');
    for (let i = 0; i < 1200; i++) { if (enabled(submitBtn(dialog() || d))) break; await wait(500); }
    if (!enabled(submitBtn(dialog() || d))) throw new Error("Whop's Submit button never became ready");
    PENDING = n;
    st('Clip ' + n.n + ' is filled in' + (RUN ? '. Submitting…' : ': check it, then press "Submit draft for review".'));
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
  box.querySelector('#ce-stop').onclick = () => { RUN = false; st('Stopping after this one…'); };
  box.querySelector('#ce-auto').onclick = async () => {
    const max = +box.querySelector('#ce-max').value || 20, gap = Math.max(5, +box.querySelector('#ce-gap').value || 12);
    if (!confirm('Submit up to ' + max + ' drafts to Whop for you, one every ' + gap + '+ seconds? Each uses the account, file and caption from Clip Engine.')) return;
    RUN = true; box.querySelector('#ce-stop').hidden = false; let done = 0;
    try {
      while (RUN && done < max) {
        const n = await fillOne(); if (!n) break;
        const b = submitBtn(dialog()); b.click();
        if (!(await markWhenClosed(n))) { SKIP.push(n.id); st('Whop didn\'t accept clip ' + n.n + ' (the form stayed open). Skipped it; stopping so you can look.'); break; }
        done++; st(done + ' submitted. Next in a few seconds…');
        await wait((gap + Math.random() * gap * 0.5) * 1000);
      }
      if (RUN) st('Done: ' + done + ' draft' + (done === 1 ? '' : 's') + ' submitted.');
    } catch (e) { st(e.message); }
    RUN = false; box.querySelector('#ce-stop').hidden = true; status();
  };

  document.body.append(box);
  setInterval(() => {  // Whop's draft form sits in the browser's top layer: move the box inside it so it stays visible
    const host = document.querySelector('dialog[open]') || document.querySelector('[role=dialog][aria-modal=true]') || document.body;
    if (box.parentElement !== host) host.append(box);
  }, 700);
  status();
  let last = location.href; setInterval(() => { if (location.href !== last) { last = location.href; status(); } }, 1500);
})();
