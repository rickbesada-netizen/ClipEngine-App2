/* Adapts the shared page to the phone: share sheet, gallery, shared-in links, and PC wording. */
(() => {
const $ = s => document.querySelector(s), all = s => [...document.querySelectorAll(s)];
const post = async (path, body) => {
  const r = await fetch(path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body || {}) });
  const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.error || 'That didn\u2019t work'); return j;
};
const say = m => { const t = $('#toast'); t.textContent = m; t.hidden = false; clearTimeout(say.h); say.h = setTimeout(() => t.hidden = true, 3200); };

// Copy, and links that open in a new tab, go through Android
Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: text => post('/api/phone/copy', { text }) } });
window.open = url => {
  if (url && url !== 'about:blank') location.href = url;
  const w = { closed: false, close(){}, location: {} };
  Object.defineProperty(w.location, 'href', { set(u){ location.href = u; } });
  return w;
};

// Links and videos shared from other apps
window.phoneInbox = async () => {
  try {
    const { items } = await post('/api/phone/inbox'); if (!items.length) return;
    const box = $('#urls'); box.value = [box.value.trim(), ...items].filter(Boolean).join('\n');
    $('.tabs [data-tab=make]').click(); say('Added. Press Find clips.');
  } catch (e) {}
};
document.addEventListener('visibilitychange', () => { if (!document.hidden) phoneInbox(); });
phoneInbox();

// Wording
const dz = $('#dropzone'), pick = $('#pick-files'), file = $('#file-in');
pick.textContent = 'Choose videos from this phone'; dz.replaceChildren(pick, file);
$('#urls').placeholder = 'Paste YouTube, Kick, Instagram, TikTok or Google Drive links here.\nOr press Share in the YouTube app and choose Clip Engine.';
all('#s-model option').forEach(o => { if (o.value === 'medium') o.remove(); });
const head = (panel, text) => all(panel + ' h2').find(h => h.textContent.trim() === text);
const hideFrom = (h, stop) => { for (let n = h; n && n !== stop; n = n.nextElementSibling) if (n.id !== 'sync-in') n.classList.add('pc-only'); };
hideFrom(head('#tab-settings', 'Free local AI (optional)'), head('#tab-settings', 'Disk space'));
hideFrom(head('#sync-panel', 'Clip videos on every laptop'), null);
$('#sync-panel h2').textContent = 'Sync with your PC';
$('#sync-panel .hint').textContent = 'Sign in with the same email and password as Clip Engine on your PC. Campaigns, captions, posted links and deadlines then match on both. Clip videos stay on the device that made them.';
all('#sync-out .row .hint').forEach(h => h.textContent = 'Already use sync on your PC? Press Sign in.');

const sh = head('#tab-settings', 'Sign-in for downloads');
if (sh){
  hideFrom(sh.nextElementSibling, head('#tab-settings', 'Free local AI (optional)'));
  const p = document.createElement('p'); p.className = 'hint';
  p.textContent = 'Only needed for sites that ask for it, mainly Instagram. You sign in on the site\u2019s own page, and the sign-in stays on this phone.';
  const row = document.createElement('div'); row.className = 'row';
  [['Instagram', 'instagram.com'], ['TikTok', 'tiktok.com'], ['Kick', 'kick.com']].forEach(([n, site]) => {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'btn'; b.textContent = 'Sign in to ' + n;
    b.onclick = () => post('/api/phone/signin', { site }).catch(e => say(e.message)); row.append(b);
  });
  sh.after(p, row);
}
const steps = all('#ytpanel .steps > li');
if (steps.length >= 2){
  steps[0].firstChild.textContent = 'Save an upload batch to your gallery.';
  steps[0].childNodes[1].textContent = ' Up to 15 new clips go into Movies/Clip Engine, each named with its finished title. Or press Share on any clip below.';
  steps[1].innerHTML = '<b>Upload them in the YouTube app.</b> The caption is copied when you press Share: paste it as the title.';
}
new MutationObserver(() => { const m = $('#yt-batch-msg'); if (/folder that just opened/.test(m.textContent)) m.textContent = m.textContent.replace('in the folder that just opened', 'in your gallery'); })
  .observe($('#yt-batch-msg'), { childList: true });

// Clip cards: Share and Save instead of Show file
function dress(){
  all('#clips .clip:not([data-phone])').forEach(card => {
    card.dataset.phone = 1;
    const ta = card.querySelector('textarea[id^=cap-]'), show = [...card.querySelectorAll('button')].find(b => b.textContent === 'Show file');
    if (!ta || !show) return;
    const id = ta.id.slice(4), row = show.parentElement;
    const mk = (label, cls, path, done) => { const b = document.createElement('button'); b.type = 'button'; b.className = cls; b.textContent = label;
      b.onclick = async () => { b.disabled = true; try { await post(path, { id }); if (done) say(done); } catch (e) { say(e.message); } b.disabled = false; }; return b; };
    show.replaceWith(mk('Save to gallery', 'btn', '/api/phone/save', 'Saved to Movies/Clip Engine'));
    const go = mk('Share clip', 'go', '/api/phone/share', 'Caption copied'); go.style.flex = '1 1 100%'; row.prepend(go);
  });
  all('#clips .elsewhere').forEach(e => { if (!e.dataset.phone){ e.dataset.phone = 1; e.textContent = 'Made on your PC. The video is there; its caption, links and deadline are here.'; } });
  all('#clips .tag').forEach(t => { if (t.textContent === 'In YouTube batch') t.textContent = 'Shared or saved for upload'; });
}
new MutationObserver(dress).observe($('#clips'), { childList: true }); dress();
new MutationObserver(() => {
  const b = $('#boot-error'); if (b && /Task Manager/.test(b.textContent)) b.textContent = 'Clip Engine isn\u2019t answering. Close it from your recent apps and open it again. Your clips are kept.';
  all('#jobs .empty').forEach(e => { if (/system tray/.test(e.textContent)) e.textContent = 'Clip Engine isn\u2019t answering. Close it from your recent apps and open it again. Your clips are kept.'; else if (/on the left/.test(e.textContent)) e.textContent = 'Each video shows its progress here. You can lock the phone or use other apps while it works.'; });
}).observe($('main'), { childList: true, subtree: true });
})();
