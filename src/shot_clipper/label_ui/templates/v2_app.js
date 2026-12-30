// Shot Clipper v2 - one page, four areas, organised around one week's session.
// Same APIs and data as the classic page (/). Included into v2.html by Jinja,
// so this file must never contain a Jinja tag opener (curly+percent, double
// curly, curly+hash).

// ---------------------------------------------------------------- basics
const S = {
  clips: [], players: [], roster: [], session: null,
  view: 'week', step: 1, queue: 'you', order: [], cur: null, muted: true,
  person: null, personWeek: 'all', personStars: 0, sel: new Set(), numbered: true,
  libFilter: 'all', videos: [], folder: localStorage.getItem('v2.videoFolder') || '',
  fps: localStorage.getItem('v2.fps') || '30',
  typed: {}, out: {}, whoDrop: {}, showSmall: false, showWho: false,
  whoSkip: new Set(JSON.parse(localStorage.getItem('whoCameSkipped') || '[]')),
};
let lang = localStorage.getItem('shotClipperLang') || 'en';

function t(key, vars) {
  // "key.one" is the singular form, used when n is 1
  if (vars && vars.n === 1 && ((I18N[lang] || {})[key + '.one'] ?? I18N.en[key + '.one'])) key += '.one';
  let s = (I18N[lang] && I18N[lang][key]) ?? I18N.en[key] ?? key;
  if (vars) for (const [k, v] of Object.entries(vars)) s = s.split(`{${k}}`).join(String(v));
  return s;
}
const $ = (sel, root = document) => root.querySelector(sel);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const enc = p => p.split('/').map(encodeURIComponent).join('/');
function el(html) { const tpl = document.createElement('template'); tpl.innerHTML = html.trim(); return tpl.content.firstElementChild; }

async function api(url, body) {
  const opts = body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) throw new Error((data && data.error) || res.statusText);
  return data;
}

let toastTimer;
function toast(msg) {
  document.querySelector('.toast')?.remove();
  const n = el(`<div class="toast" role="status">${esc(msg)}</div>`);
  document.body.appendChild(n);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => n.remove(), 3200);
}

// ---------------------------------------------------------------- dates & sessions
function dateOf(c) {
  const m = (c.video || '').match(/(20\d{2})(\d{2})(\d{2})[_-]?\d{6}/);
  return m ? `${m[1]}-${m[2]}-${m[3]}` : 'unknown';
}
const sessKey = d => d.replace(/-/g, '');
function fmtDate(d, long) {
  if (d === 'unknown') return t('date.unknown');
  return new Date(d + 'T00:00:00').toLocaleDateString(lang === 'zh' ? 'zh-CN' : 'en-US',
    long ? { weekday: 'long', month: 'long', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' });
}
function sessions() {
  const set = new Set(S.clips.map(dateOf));
  for (const s of S.players) set.add(`${s.session.slice(0, 4)}-${s.session.slice(4, 6)}-${s.session.slice(6, 8)}`);
  return [...set].sort((a, b) => (a === 'unknown') - (b === 'unknown') || b.localeCompare(a));
}
const weekClips = () => S.clips.filter(c => dateOf(c) === S.session);
const weekPlayers = () => S.players.find(s => s.session === sessKey(S.session || ''));

// ---------------------------------------------------------------- AI buckets
// The same thresholds as the classic Review, but shown as queues you choose
// instead of hidden by settings.
const SURE_MISS_BELOW = 0.2, UNSURE_FROM = 0.4, SURE_MAKE_FROM = 0.8;
const isDone = c => c.label === 'no_goal' || (c.label === 'goal' && c.stars != null);
function bucket(c) {
  if (isDone(c)) return 'done';
  const s = c.prelabel_score;
  if (s != null && s < SURE_MISS_BELOW) return 'miss';
  if (c.ai_rated && !c.ai_reel && s != null && (s < UNSURE_FROM || s >= SURE_MAKE_FROM)) return s >= SURE_MAKE_FROM ? 'goal' : 'miss';
  return 'you';
}
const showsAi = c => c.ai_stars != null && !isDone(c) && c.label !== 'no_goal';

// ---------------------------------------------------------------- loading
async function loadClips() {
  try { S.clips = (await api('/api/clips')).clips || []; } catch (e) { S.clips = []; }
}
async function loadPlayers() {
  try { S.players = (await api('/api/players')).sessions || []; } catch (e) { S.players = []; }
  S.likely = {}; S.crop = {};
  for (const s of S.players) for (const card of s.cards || []) for (const c of card.clips) {
    if (c.likely) S.likely[c.path] = c.likely;
    if (c.crop) S.crop[c.path] = true;
  }
}
async function loadRoster() {
  try { S.roster = (await api('/api/roster')).players || []; } catch (e) { S.roster = []; }
}
async function reload(what = ['clips', 'players', 'roster']) {
  await Promise.all(what.map(w => ({ clips: loadClips, players: loadPlayers, roster: loadRoster })[w]()));
  const all = sessions();
  if (!all.includes(S.session)) S.session = all[0] || null;
  renderChrome();
}

// ---------------------------------------------------------------- thumbnails
// at most 4 in flight, and only once near the screen (big grids would
// otherwise flood the hosted server)
const thumbQ = []; let thumbActive = 0;
function pumpThumbs() {
  while (thumbActive < 4 && thumbQ.length) {
    const { img, src } = thumbQ.shift();
    if (!img.isConnected) continue;
    thumbActive++;
    const done = () => { thumbActive--; pumpThumbs(); };
    img.addEventListener('load', done, { once: true });
    img.addEventListener('error', done, { once: true });
    img.src = src;
  }
}
const thumbObs = new IntersectionObserver(entries => {
  for (const e of entries) if (e.isIntersecting) {
    thumbObs.unobserve(e.target);
    thumbQ.push({ img: e.target, src: e.target.dataset.src });
    pumpThumbs();
  }
}, { rootMargin: '500px 0px' });
function lazyImgs(root) { root.querySelectorAll('img[data-src]').forEach(i => thumbObs.observe(i)); }
const thumbUrl = p => '/thumbnail/' + enc(p);
const cropUrl = p => (S.crop[p] ? '/player-crop/' : '/thumbnail/') + enc(p);

// ---------------------------------------------------------------- chrome
const VIEW = $('#view-inner');
function renderChrome() {
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  document.querySelectorAll('[data-t]').forEach(n => { n.textContent = t(n.dataset.t); });
  document.querySelectorAll('.lang button').forEach(b => b.classList.toggle('on', b.dataset.lang === lang));
  $('#lang-mini').textContent = lang === 'zh' ? 'EN' : '中文';
  document.querySelectorAll('.nav').forEach(b => b.classList.toggle('on', b.dataset.view === S.view));
  const pick = $('#session-pick');
  pick.innerHTML = sessions().map(d => `<option value="${d}">${esc(fmtDate(d))}</option>`).join('');
  if (S.session) pick.value = S.session;
  pick.hidden = !(S.view === 'week' || S.view === 'library') || !S.session;
  const you = weekClips().filter(c => bucket(c) === 'you').length;
  $('#count-week').textContent = you || '';
  const running = S.videos.filter(v => v.job && ['queued', 'running'].includes(v.job.state)).length;
  $('#count-add').textContent = running || '';
}

function setTitle(title, sub) {
  $('#title').textContent = title;
  $('#subtitle').textContent = sub || '';
  document.title = `${title} · Shot Clipper`;
}

function go(view, opts = {}) {
  S.view = view;
  Object.assign(S, opts);
  closeOverlay();
  if (view !== 'week' || S.step !== 1) document.querySelector('.stage video')?.pause();
  render();
  $('#view').scrollTop = 0;
}

function render() {
  renderChrome();
  if (S.view === 'week') renderWeek();
  else if (S.view === 'players') S.person ? renderPerson() : renderPeople();
  else if (S.view === 'library') renderLibrary();
  else renderAdd();
}

// ================================================================ THIS WEEK
function weekStats() {
  const wc = weekClips();
  const you = wc.filter(c => bucket(c) === 'you').length;
  const ai = wc.filter(c => bucket(c) === 'goal' || bucket(c) === 'miss').length;
  const ws = weekPlayers();
  const unnamed = ws ? (ws.cards || []).filter(c => !c.name).reduce((n, c) => n + c.clips.filter(x => x.label !== 'no_goal').length, 0) : null;
  const named = new Set(wc.filter(c => c.label === 'goal' && c.scorer).map(c => c.scorer)).size;
  return { you, ai, unnamed, named, total: wc.length };
}

function renderWeek() {
  if (!S.session) {
    setTitle(t('week.title'));
    VIEW.innerHTML = `<div class="empty-state"><h2>${t('week.noneTitle')}</h2><p>${t('week.noneText')}</p>
      <button class="btn primary" onclick="go('add')">${t('nav.add')}</button></div>`;
    return;
  }
  const st = weekStats();
  setTitle(fmtDate(S.session, true), t('week.sub', { n: st.total }));
  const clock = n => `<span class="clock${n ? '' : ' zero'}">${n == null ? '–' : n || '✓'}</span>`;
  VIEW.innerHTML = `
    <div class="steps">
      <button class="step${S.step === 1 ? ' on' : ''}" data-step="1"><div><div class="n">1</div><div class="t">${t('step1.t')}</div><div class="d"${!st.you && st.ai ? ' style="color:var(--clock)"' : ''}>${!st.you && st.ai ? t('step1.ai', { n: st.ai }) : t('step1.d')}</div></div>${clock(st.you)}</button>
      <button class="step${S.step === 2 ? ' on' : ''}" data-step="2"><div><div class="n">2</div><div class="t">${t('step2.t')}</div><div class="d">${t('step2.d')}</div></div>${clock(st.unnamed)}</button>
      <button class="step${S.step === 3 ? ' on' : ''}" data-step="3"><div><div class="n">3</div><div class="t">${t('step3.t')}</div><div class="d">${t('step3.d')}</div></div><span class="clock small">${st.named}</span></button>
    </div>
    <div id="step-body"></div>`;
  VIEW.querySelectorAll('.step').forEach(b => b.onclick = () => { S.step = +b.dataset.step; S.order = []; renderWeek(); });
  const body = $('#step-body');
  if (S.step === 1) renderCheck(body);
  else if (S.step === 2) renderNaming(body);
  else renderHighlights(body);
}

// ---------------------------------------------------------------- step 1: check shots
function queueList(q) { return weekClips().filter(c => bucket(c) === q); }

function startQueue(q) {
  S.queue = q;
  S.order = queueList(q).map(c => c.path);
  S.cur = S.order[0] || null;
}

function renderCheck(body) {
  const counts = { you: 0, goal: 0, miss: 0, done: 0 };
  for (const c of weekClips()) counts[bucket(c)]++;
  if (!S.order.length || !S.order.includes(S.cur)) {
    // pick the first queue with work, keeping the one you chose if it still has some
    const q = counts[S.queue] && S.queue !== 'done' ? S.queue : ['you', 'goal', 'miss'].find(k => counts[k]) || S.queue;
    startQueue(q);
  }
  const qbtn = (k) => `<button class="queue${S.queue === k ? ' on' : ''}" data-q="${k}">${t('q.' + k)} <b>${counts[k]}</b></button>`;
  body.innerHTML = `<div class="queues">${qbtn('you')}${qbtn('goal')}${qbtn('miss')}${qbtn('done')}</div>
    <div class="queue-note" id="queue-note"></div><div id="check-area"></div>`;
  body.querySelectorAll('.queue').forEach(b => b.onclick = () => { startQueue(b.dataset.q); renderCheck(body); });
  const note = $('#queue-note');
  const left = S.order.filter(p => bucket(clipBy(p)) === S.queue).length;
  if (S.queue === 'goal' && left) {
    note.innerHTML = `<span>${t('q.goalNote')}</span><button class="btn small" id="bulk">${t('q.acceptAll', { n: left })}</button>`;
    $('#bulk').onclick = () => bulkAccept('goal');
  } else if (S.queue === 'miss' && left) {
    note.innerHTML = `<span>${t('q.missNote')}</span><button class="btn small" id="bulk">${t('q.missAll', { n: left })}</button>`;
    $('#bulk').onclick = () => bulkAccept('miss');
  } else if (S.queue === 'you') note.textContent = t('q.youNote');
  else note.textContent = '';
  const area = $('#check-area');
  const c = S.cur && clipBy(S.cur);
  if (!c) {
    const next = counts.you ? 'you' : counts.goal ? 'goal' : counts.miss ? 'miss' : null;
    area.innerHTML = `<div class="empty-state"><h2>${t('check.doneTitle')}</h2><p>${next ? t('check.doneMore', { q: t('q.' + next), n: counts[next] }) : t('check.doneAll')}</p>
      ${next ? `<button class="btn" data-q="${next}">${t('q.' + next)}</button>` : ''}
      <button class="btn primary" id="to-names">${t('check.toNames')}</button></div>`;
    area.querySelector('[data-q]')?.addEventListener('click', e => { startQueue(e.target.dataset.q); renderCheck(body); });
    $('#to-names').onclick = () => { S.step = 2; renderWeek(); };
    return;
  }
  const pos = S.order.indexOf(c.path) + 1;
  area.innerHTML = `<div class="check">
      <div><div class="stage"><video id="vid" src="/video/${enc(c.path)}" autoplay loop playsinline controls ${S.muted ? 'muted' : ''}></video></div>
        <div class="stage-meta"><span>${esc(c.video)} · ${esc(c.shot)}</span><span>${t('check.pos', { i: pos, n: S.order.length, left })}</span></div></div>
      <div class="panel" id="panel"></div></div>`;
  $('#vid').onvolumechange = e => { S.muted = e.target.muted; };
  renderPanel($('#panel'), c, {
    after: (what) => {
      if (what === 'miss' || what === 'accept' || what === 'complete') nextClip();
      else renderCheck(body);
    },
    nav: true,
  });
}

function clipBy(path) { return S.clips.find(c => c.path === path); }

function nextClip() {
  const i = S.order.indexOf(S.cur);
  const rest = [...S.order.slice(i + 1), ...S.order.slice(0, i)];
  S.cur = S.queue === 'done' ? (S.order[i + 1] || null) : rest.find(p => bucket(clipBy(p)) === S.queue) || null;
  renderWeek();
}
function prevClip() {
  const i = S.order.indexOf(S.cur);
  if (i > 0) { S.cur = S.order[i - 1]; renderWeek(); }
}

async function bulkAccept(kind) {
  const list = S.order.map(clipBy).filter(c => c && bucket(c) === kind);
  if (!list.length) return;
  if (!confirm(kind === 'goal' ? t('q.confirmGoal', { n: list.length }) : t('q.confirmMiss', { n: list.length }))) return;
  try {
    if (kind === 'goal') {
      const fresh = list.filter(c => !c.label);
      const stars = Object.fromEntries(fresh.filter(c => c.ai_stars).map(c => [c.path, c.ai_stars]));
      if (fresh.length) await api('/api/label-bulk', { clips: fresh.map(c => c.path), label: 'goal', source: 'ai', stars });
      // goals someone already named but nobody rated: just the AI's stars
      for (const c of list.filter(c => c.label === 'goal' && c.ai_stars)) await api('/api/star', { clip: c.path, stars: c.ai_stars });
    } else {
      await api('/api/label-bulk', { clips: list.filter(c => !c.label).map(c => c.path), label: 'no_goal', source: 'ai' });
    }
    toast(kind === 'goal' ? t('q.doneGoal', { n: list.length }) : t('q.doneMiss', { n: list.length }));
  } catch (e) { toast(t('err.save') + ' ' + e.message); }
  await reload(['clips']);
  S.order = [];
  renderWeek();
}

// ---------------------------------------------------------------- the decision panel
// Used by Check shots and by the preview sheet (Library, Players).
const usesScorer = () => S.clips.some(c => c.scorer);

function namePool(c) {
  const ws = S.players.find(s => s.session === sessKey(dateOf(c)));
  const likely = (S.likely[c.path] || []).filter(n => n !== c.scorer);
  return { likely, others: [...new Set([...((ws && ws.today) || []), ...S.roster])].filter(n => !likely.includes(n)) };
}

function renderPanel(root, c, opts) {
  const score = c.prelabel_score;
  const aiLine = score != null ? `<div class="ai-call">
      <div class="line">${t('ai.thinks')} <b>${score >= 0.5 ? t('goal') : t('miss')}</b> · ${t('ai.sure', { p: Math.round((score >= 0.5 ? score : 1 - score) * 100) })}
        ${c.ai_stars ? ` · <span style="color:var(--star)">${'★'.repeat(c.ai_stars)}</span>` : ''}${c.ai_scorer ? ` · <b>${esc(c.ai_scorer)}</b>` : ''}</div>
      <div class="meter"><i style="width:${Math.round(score * 100)}%"></i></div>
      ${showsAi(c) ? `<button class="btn primary" data-act="accept">${t('ai.accept')} <kbd>Enter</kbd></button>` : ''}
    </div>` : '';
  const goal = c.label === 'goal';
  const pool = namePool(c);
  root.innerHTML = `${aiLine}
    <div class="calls">
      <button class="call goal${goal ? ' on' : ''}" data-act="goal">${t('goal').toUpperCase()}<small>${t('goal.d')} · G</small></button>
      <button class="call miss${c.label === 'no_goal' ? ' on' : ''}" data-act="miss">${t('miss').toUpperCase()}<small>${t('miss.d')} · N</small></button>
    </div>
    ${goal ? `<div class="block"><label>${t('stars.label')}</label>
      <div class="stars">${[1, 2, 3, 4, 5].map(n => `<button data-star="${n}" class="${n <= (c.stars || 0) ? 'on' : ''}" aria-label="${n}">★</button>`).join('')}</div>
      <div class="star-hint" id="star-hint">${c.stars ? t('stars.' + c.stars) : t('stars.pick')}</div></div>
    <div class="block"><label>${t('scorer.label')}</label>
      <div class="pills" id="who">${[...pool.likely.map(n => [n, 1]), ...(c.scorer ? [[c.scorer, 0]] : []), ...pool.others.filter(n => n !== c.scorer).slice(0, 14).map(n => [n, 0])]
        .map(([n, like]) => `<button class="pill${like ? ' like' : ''}${n === c.scorer ? ' on' : ''}" data-name="${esc(n)}">${esc(n)}</button>`).join('')}</div>
      <input class="field" id="who-new" placeholder="${t('scorer.type')}"></div>` : ''}
    ${opts.nav ? `<div class="navrow"><button class="btn ghost small" data-act="prev">← ${t('prev')}</button>
      <span>${t('keys')}</span><button class="btn ghost small" data-act="next">${t('next')} →</button></div>` : ''}`;
  root.onclick = async (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.act) return panelAct(c, b.dataset.act, opts);
    if (b.dataset.star) return panelStar(c, +b.dataset.star, opts);
    if (b.dataset.name) return panelScorer(c, b.dataset.name, opts);
  };
  root.querySelectorAll('[data-star]').forEach(b => {
    b.onmouseenter = () => { $('#star-hint', root).textContent = t('stars.' + b.dataset.star); };
    b.onmouseleave = () => { $('#star-hint', root).textContent = c.stars ? t('stars.' + c.stars) : t('stars.pick'); };
  });
  const inp = $('#who-new', root);
  if (inp) inp.onkeydown = e => { if (e.key === 'Enter' && inp.value.trim()) { e.preventDefault(); panelScorer(c, inp.value.trim(), opts); } };
  S.panel = { c, opts };
}

async function panelAct(c, act, opts) {
  try {
    if (act === 'prev') return prevClip();
    if (act === 'next') return nextClip();
    if (act === 'accept') {
      const scorer = c.scorer || c.ai_scorer || null;
      await api('/api/label', { clip: c.path, label: 'goal', stars: c.ai_stars, ...(scorer ? { scorer } : {}) });
      Object.assign(c, { label: 'goal', stars: c.ai_stars, scorer, label_source: null });
      return opts.after('accept');
    }
    if (act === 'goal' || act === 'miss') {
      const label = act === 'goal' ? 'goal' : 'no_goal';
      if (c.label === label) return;
      await api('/api/label', { clip: c.path, label });
      c.label = label; c.label_source = null;
      if (label === 'no_goal') { c.stars = null; c.scorer = null; }
      return opts.after(act);
    }
  } catch (e) { toast(t('err.save') + ' ' + e.message); }
}

async function panelStar(c, n, opts) {
  try {
    if (c.label !== 'goal') { await api('/api/label', { clip: c.path, label: 'goal' }); c.label = 'goal'; }
    await api('/api/star', { clip: c.path, stars: n });
    c.stars = n;
    opts.after(c.scorer || !usesScorer() ? 'complete' : 'stars');
  } catch (e) { toast(t('err.save') + ' ' + e.message); }
}

async function panelScorer(c, name, opts) {
  try {
    await api('/api/players/name', { name, clips: [c.path] });
    if (c.label !== 'goal') c.label = 'goal';
    c.scorer = name;
    if (!S.roster.includes(name)) S.roster.push(name);
    opts.after(c.stars != null ? 'complete' : 'scorer');
  } catch (e) { toast(t('err.save') + ' ' + e.message); }
}

document.addEventListener('keydown', (e) => {
  const tag = (e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'select' || tag === 'textarea') return;
  if (e.key === 'Escape') { closeMenu(); closeOverlay(); return; }
  if (document.querySelector('.menu')) return;
  const inSheet = !!document.querySelector('#overlay .scrim');
  const onCheck = S.view === 'week' && S.step === 1 && $('#vid');
  if (!(inSheet || onCheck) || !S.panel) return;
  if (e.key === 'Enter' && tag === 'button') return;
  const { c, opts } = S.panel;
  const k = e.key.toLowerCase();
  if (k === 'g') panelAct(c, 'goal', opts);
  else if (k === 'n' || k === 'x') panelAct(c, 'miss', opts);
  else if ('12345'.includes(k) && k.length === 1) panelStar(c, +k, opts);
  else if (k === 'enter' && showsAi(c)) { e.preventDefault(); panelAct(c, 'accept', opts); }
  else if (!inSheet && k === 'arrowright') nextClip();
  else if (!inSheet && k === 'arrowleft') prevClip();
  else if (k === 'm') { const v = document.querySelector('video'); if (v) v.muted = !v.muted; }
  else if (k === 'r') { const v = document.querySelector('video'); if (v) { v.currentTime = 0; v.play(); } }
});

// ---------------------------------------------------------------- step 2: name players
// Who came (one tile per big AI group, name it once) seeds the look-alike
// names; the cards below are one per named person plus the unnamed rest of
// each AI group. Tap any photo to fix that one goal.
const goalsOf = card => card.clips.filter(c => c.label !== 'no_goal');
const cardShown = card => !!card.hint || goalsOf(card).length >= 3;

function whoTiles(ws) {
  return (ws.groups || []).map(g => {
    const goals = goalsOf(g);
    const picks = goals.filter(c => c.crop).sort((a, b) => (b.area || 0) - (a.area || 0)).slice(0, 3);
    return goals.length >= 3 && picks.length ? { g, goals, picks } : null;
  }).filter(Boolean);
}
const tileKept = tile => tile.picks.filter(c => !(S.whoDrop[tile.g.id] || new Set()).has(c.path));
function tileName(tile) {
  const names = new Set(tileKept(tile).map(c => c.scorer || ''));
  return names.size === 1 && !names.has('') ? [...names][0] : null;
}

function pillsFor({ likely = [], current = null, typed = '', ws, onPick }) {
  const q = typed.trim().toLowerCase();
  const all = [...new Set([...likely, ...((ws && ws.today) || []), ...S.roster])].filter(n => n !== current);
  return all.filter(n => !q || n.toLowerCase().includes(q)).slice(0, 14)
    .map(n => `<button class="pill${likely.includes(n) ? ' like' : ''}" data-pick="${esc(n)}">${esc(n)}</button>`).join('');
}

function renderNaming(body) {
  const ws = weekPlayers();
  if (!ws) {
    body.innerHTML = `<div class="empty-state"><h2>${t('names.noneTitle')}</h2><p>${t('names.noneText')}</p></div>`;
    return;
  }
  const tiles = whoTiles(ws);
  const active = tiles.filter(x => !S.whoSkip.has(x.g.id));
  const named = active.filter(tileName).length;
  const whoOpen = S.showWho || named < active.length;
  body.innerHTML = '';
  if (tiles.length) {
    const sec = el(`<section><div class="section-h"><h2>${t('who.title')}</h2><span class="sub">${t('who.progress', { done: named, total: active.length })}</span>
      <span class="spacer"></span><button class="btn ghost small" id="who-toggle">${whoOpen ? t('hide') : t('show')}</button></div>
      ${whoOpen ? `<p class="sub" style="color:var(--fog);margin:-4px 0 12px">${t('who.text')}</p><div class="who-grid"></div>` : ''}</section>`);
    body.appendChild(sec);
    $('#who-toggle', sec).onclick = () => { S.showWho = !whoOpen; renderNaming(body); };
    const grid = $('.who-grid', sec);
    if (grid) tiles.forEach((tile, i) => grid.appendChild(whoTile(tile, i + 1, ws, body)));
  }
  const unnamed = (ws.cards || []).filter(c => !c.name);
  const big = unnamed.filter(cardShown), small = unnamed.filter(c => !cardShown(c));
  const namedCards = (ws.cards || []).filter(c => c.name);
  const left = unnamed.reduce((n, c) => n + goalsOf(c).length, 0);
  const sec2 = el(`<section><div class="section-h"><h2>${t('scored.title')}</h2><span class="sub">${left ? t('scored.left', { n: left }) : t('scored.none')}</span>
    ${left ? '' : `<span class="spacer"></span><button class="btn primary small" data-sum>${t('sum.open')}</button>`}</div>
    <p class="sub" style="color:var(--fog);margin:-4px 0 12px">${t('scored.text')}</p><div class="cards"></div></section>`);
  body.appendChild(sec2);
  sec2.querySelector('[data-sum]')?.addEventListener('click', () => { S.step = 3; renderWeek(); });
  const cards = $('.cards', sec2);
  (S.showSmall ? [...big, ...small] : big).forEach((card, i) => cards.appendChild(nameCard(card, i + 1, ws, body)));
  if (small.length) {
    const b = el(`<button class="btn ghost">${S.showSmall ? t('scored.hideSmall') : t('scored.showSmall', { n: small.length })}</button>`);
    b.onclick = () => { S.showSmall = !S.showSmall; renderNaming(body); };
    cards.appendChild(b);
  }
  if (namedCards.length) {
    cards.appendChild(el(`<div class="section-h"><h2>${t('scored.named')}</h2><span class="sub">${namedCards.length}</span></div>`));
    namedCards.forEach((card, i) => cards.appendChild(nameCard(card, i + 1, ws, body)));
  }
  lazyImgs(body);
}

function whoTile(tile, n, ws, body) {
  const { g } = tile;
  const name = tileName(tile), skipped = S.whoSkip.has(g.id), kept = tileKept(tile);
  const card = el(`<div class="card${name ? ' done' : ''}" style="${skipped ? 'opacity:.5' : ''}">
    <div class="card-head"><b style="font-family:var(--board);font-size:17px">#${n}</b><span class="sub" style="color:var(--fog)">${t('goals', { n: tile.goals.length })}</span>
      <span class="spacer"></span>${name ? `<span class="tag ok">✓ ${esc(name)}</span>` : ''}</div>
    <div class="crops">${tile.picks.map(c => `<button class="tile portrait${(S.whoDrop[g.id] || new Set()).has(c.path) ? ' out' : ''}" data-path="${esc(c.path)}" title="${t('who.drop')}"><img data-src="${cropUrl(c.path)}" alt=""></button>`).join('')}</div>
    ${skipped ? '' : kept.length ? `<input class="field" placeholder="${t('who.placeholder')}" value="${esc(name || '')}"><div class="pills" style="margin-top:8px"></div>` : `<div class="sub" style="color:var(--fog)">${t('who.allDropped')}</div>`}
    <button class="btn ghost small" data-skip style="margin-top:6px">${skipped ? t('who.unskip') : t('who.skip')}</button></div>`);
  card.querySelectorAll('.crops .tile').forEach(b => b.onclick = () => {
    const set = S.whoDrop[g.id] = S.whoDrop[g.id] || new Set();
    set.has(b.dataset.path) ? set.delete(b.dataset.path) : set.add(b.dataset.path);
    renderNaming(body);
  });
  const inp = $('input', card), pills = $('.pills', card);
  if (inp) {
    // a named tile only offers names once you start typing a new one
    const fill = () => { pills.innerHTML = name && inp.value === name ? '' : pillsFor({ likely: name ? [] : (g.likely || []), current: name, typed: inp.value === (name || '') ? '' : inp.value, ws }); };
    fill();
    inp.oninput = fill;
    inp.onkeydown = e => { if (e.key === 'Enter' && inp.value.trim()) nameClips(kept.map(c => c.path), inp.value.trim(), body); };
    pills.onclick = e => { const b = e.target.closest('[data-pick]'); if (b) nameClips(kept.map(c => c.path), b.dataset.pick, body); };
  }
  $('[data-skip]', card).onclick = () => {
    skipped ? S.whoSkip.delete(g.id) : S.whoSkip.add(g.id);
    localStorage.setItem('whoCameSkipped', JSON.stringify([...S.whoSkip]));
    renderNaming(body);
  };
  return card;
}

function nameCard(card, n, ws, body) {
  const named = !!card.name;
  const out = S.out[card.id] || new Set();
  const goals = goalsOf(card);
  const kept = named ? goals : goals.filter(c => !out.has(c.path));
  const typed = S.typed[card.id];
  const value = typed ?? card.name ?? card.hint ?? card.suggested ?? '';
  const tag = named ? `<span class="tag ok">✓ ${t('confirmed')}</span>`
    : typed === undefined && card.hint ? `<span class="tag hint">${t('scored.fromWho')}</span>`
    : typed === undefined && card.suggested ? `<span class="tag hint">${t('scored.aiGuess')}</span>` : '';
  const node = el(`<div class="card${named ? ' done' : ''}">
    <div class="card-head"><input class="field" value="${esc(value)}" placeholder="${t('scored.placeholder', { n })}">${tag}
      <span class="sub" style="color:var(--fog)">${t('goals', { n: kept.length })}</span>
      <button class="btn ${named ? '' : 'primary'}" data-ok>${named ? t('rename') : t('confirm')}</button></div>
    <div class="pills" style="margin-bottom:10px"></div>
    <div class="strip">${card.clips.map(c => `<button class="tile portrait${out.has(c.path) || c.label === 'no_goal' ? ' out' : ''}" data-path="${esc(c.path)}" title="${t('scored.tapToFix')}"><img data-src="${cropUrl(c.path)}" alt=""></button>`).join('')}</div></div>`);
  const inp = $('input', node), pills = $('.pills', node), ok = $('[data-ok]', node);
  const ready = () => inp.value.trim() && kept.length && (!named || inp.value.trim() !== card.name);
  const fill = () => {
    pills.innerHTML = named && S.typed[card.id] === undefined ? ''
      : pillsFor({ likely: named ? [] : (card.likely || []), current: card.name, typed: S.typed[card.id] === undefined ? '' : inp.value, ws });
    ok.disabled = !ready();
  };
  fill();
  inp.oninput = () => { S.typed[card.id] = inp.value; fill(); };
  const confirmCard = (name) => { delete S.typed[card.id]; nameClips(kept.map(c => c.path), name, body); };
  inp.onkeydown = e => { if (e.key === 'Enter' && ready()) confirmCard(inp.value.trim()); };
  ok.onclick = () => ready() && confirmCard(inp.value.trim());
  pills.onclick = e => { const b = e.target.closest('[data-pick]'); if (b) confirmCard(b.dataset.pick); };
  node.querySelectorAll('.strip .tile').forEach(b => b.onclick = (e) => {
    e.stopPropagation();
    const c = card.clips.find(x => x.path === b.dataset.path);
    if (c.label === 'no_goal') return openPreview(c.path);
    openClipMenu(c, card, b, body);
  });
  return node;
}

async function nameClips(paths, name, body) {
  if (!paths.length || !name) return;
  try { await api('/api/players/name', { name, clips: paths }); }
  catch (e) { toast(t('err.save') + ' ' + e.message); return; }
  const keep = $('#view').scrollTop;
  await reload();
  renderWeek();
  $('#view').scrollTop = keep;
  // the next card waiting for a name gets the cursor
  const nextInput = [...document.querySelectorAll('#step-body .card:not(.done) input.field')][0];
  nextInput?.focus({ preventScroll: true });
}

function closeMenu() { document.querySelector('.menu')?.remove(); }
function openClipMenu(c, card, anchor, body) {
  closeMenu();
  const ws = weekPlayers();
  const likely = (c.likely || []).filter(n => n !== c.scorer);
  const isOut = (S.out[card.id] || new Set()).has(c.path);
  const m = el(`<div class="menu" role="dialog">
    <h4>${c.scorer ? t('menu.named', { name: esc(c.scorer) }) : t('menu.title')}</h4>
    <div class="pills" data-likely></div>
    <input class="field" placeholder="${t('scorer.type')}">
    <div class="pills" data-others></div>
    <div class="acts">
      <button class="btn small" data-a="miss" style="color:var(--miss)">${t('menu.notGoal')}</button>
      ${c.scorer ? `<button class="btn small" data-a="remove">${t('menu.remove')}</button>` : ''}
      ${!card.name ? `<button class="btn small" data-a="out">${isOut ? t('menu.putBack') : t('menu.leaveOut')}</button>` : ''}
      <button class="btn small" data-a="play">▶ ${t('menu.play')}</button>
    </div></div>`);
  document.body.appendChild(m);
  const inp = $('input', m);
  const fill = () => {
    $('[data-likely]', m).innerHTML = likely.map(n => `<button class="pill like" data-pick="${esc(n)}">${esc(n)}</button>`).join('');
    const q = inp.value.trim().toLowerCase();
    $('[data-others]', m).innerHTML = [...new Set([...((ws && ws.today) || []), ...S.roster])]
      .filter(n => n !== c.scorer && !likely.includes(n) && (!q || n.toLowerCase().includes(q))).slice(0, 12)
      .map(n => `<button class="pill" data-pick="${esc(n)}">${esc(n)}</button>`).join('');
  };
  fill();
  inp.oninput = fill;
  inp.onkeydown = e => { if (e.key === 'Enter' && inp.value.trim()) { closeMenu(); nameClips([c.path], inp.value.trim(), body); } };
  m.onclick = async (e) => {
    e.stopPropagation();
    const p = e.target.closest('[data-pick]');
    if (p) { closeMenu(); return nameClips([c.path], p.dataset.pick, body); }
    const a = e.target.closest('[data-a]')?.dataset.a;
    if (!a) return;
    closeMenu();
    if (a === 'play') return openPreview(c.path);
    if (a === 'out') {
      const set = S.out[card.id] = S.out[card.id] || new Set();
      set.has(c.path) ? set.delete(c.path) : set.add(c.path);
      return renderNaming(body);
    }
    try {
      if (a === 'remove') await api('/api/scorer', { clip: c.path, scorer: null });
      if (a === 'miss') await api('/api/label', { clip: c.path, label: 'no_goal' });
    } catch (err) { return toast(t('err.save') + ' ' + err.message); }
    await reload(); renderWeek();
  };
  if (window.innerWidth > 760) {
    const r = anchor.getBoundingClientRect();
    m.style.left = `${Math.max(8, Math.min(r.left, innerWidth - m.offsetWidth - 8))}px`;
    m.style.top = `${r.bottom + 6 + m.offsetHeight < innerHeight ? r.bottom + 6 : Math.max(8, r.top - m.offsetHeight - 6)}px`;
  }
  inp.focus({ preventScroll: true });
}
document.addEventListener('click', e => { const m = document.querySelector('.menu'); if (m && !m.contains(e.target)) closeMenu(); });

// ---------------------------------------------------------------- step 3: highlights
// The day's summary: team totals, a leaderboard against the previous
// session, the top play, and a text version to paste into the group chat.
// Misses carry no shooter, so shooting % exists for the team, not per player.
function daySummary(date) {
  const wc = S.clips.filter(c => dateOf(c) === date);
  const goals = wc.filter(c => c.label === 'goal' || bucket(c) === 'goal');
  const misses = wc.filter(c => c.label === 'no_goal' || bucket(c) === 'miss').length;
  const rows = {};
  for (const c of goals) if (c.scorer) {
    const r = rows[c.scorer] = rows[c.scorer] || { name: c.scorer, goals: 0, top: 0, five: 0, assists: 0, stars: 0, clips: [] };
    r.goals++; r.stars += effStars(c); r.clips.push(c);
    if (effStars(c) >= 4) r.top++;
    if (effStars(c) === 5) r.five++;
  }
  for (const c of goals) if (c.assist && rows[c.assist]) rows[c.assist].assists++;
  const prevDate = sessions().filter(d => d !== 'unknown' && d < date)[0];
  const prev = {};
  if (prevDate) for (const c of S.clips) if (dateOf(c) === prevDate && c.label === 'goal' && c.scorer) prev[c.scorer] = (prev[c.scorer] || 0) + 1;
  const list = Object.values(rows).sort((a, b) => b.goals - a.goals || b.top - a.top || a.name.localeCompare(b.name));
  for (const r of list) r.delta = prevDate ? (prev[r.name] != null ? r.goals - prev[r.name] : null) : undefined;
  return { goals: goals.length, misses, unnamed: goals.filter(c => !c.scorer).length, list, prevDate,
           best: sortBest(goals)[0], pct: goals.length + misses ? Math.round(goals.length / (goals.length + misses) * 100) : 0 };
}

function summaryText(date, s) {
  const lines = [t('sum.textHead', { date: fmtDate(date, true) }),
    t('sum.textTeam', { g: s.goals, a: s.goals + s.misses, p: s.pct, n: s.list.length })];
  s.list.forEach((r, i) => lines.push(t('sum.textRow', { i: i + 1, name: r.name, n: r.goals, top: r.top })
    + (r.delta ? ` (${r.delta > 0 ? '+' : ''}${r.delta})` : '')));
  return lines.join('\n');
}

function renderSummary(body) {
  const s = daySummary(S.session);
  if (!s.list.length) return;
  const max = Math.max(...s.list.map(r => r.goals));
  const delta = r => r.delta === undefined ? '' : r.delta === null ? `<span class="tag">${t('sum.new')}</span>`
    : `<span style="color:${r.delta > 0 ? 'var(--make)' : r.delta < 0 ? 'var(--miss)' : 'var(--fog)'}">${r.delta > 0 ? '▲' : r.delta < 0 ? '▼' : '='} ${Math.abs(r.delta) || ''}</span>`;
  const sec = el(`<section class="summary">
    <div class="section-h"><h2>${t('sum.title')}</h2><span class="sub">${s.prevDate ? t('sum.vs', { date: fmtDate(s.prevDate) }) : ''}</span>
      <span class="spacer"></span><button class="btn small" id="copy-sum">${t('sum.copy')}</button></div>
    ${s.unnamed ? `<p style="color:var(--clock);margin:-4px 0 12px">${t('sum.partial', { n: s.unnamed })}</p>` : ''}
    <div class="sum-grid">
      <div class="sum-team">
        <div class="sum-stat"><span class="clock">${s.goals}</span><span>${t('sum.goals')}</span></div>
        <div class="sum-stat"><span class="clock small">${s.goals + s.misses}</span><span>${t('sum.shots')}</span></div>
        <div class="sum-stat"><span class="clock small">${s.pct}%</span><span>${t('sum.pct')}</span></div>
        <div class="sum-stat"><span class="clock small">${s.list.length}</span><span>${t('sum.players')}</span></div>
        ${s.best ? `<button class="tile sum-best" data-play="${esc(s.best.path)}"><img data-src="${thumbUrl(s.best.path)}" alt="">
          <span class="badge stars">${'★'.repeat(effStars(s.best))}</span>
          <div class="cap"><span>${t('sum.best')}${s.best.scorer ? ': ' + esc(s.best.scorer) : ''}</span><span style="color:var(--chalk)">▶</span></div></button>` : ''}
      </div>
      <table class="board"><thead><tr><th></th><th>${t('sum.player')}</th><th>${t('sum.goals')}</th><th>4★+</th><th>${t('sum.assists')}</th><th>${s.prevDate ? t('sum.change') : ''}</th></tr></thead>
        <tbody>${s.list.map((r, i) => `<tr data-name="${esc(r.name)}"><td class="rk">${i + 1}</td><td class="nm">${esc(r.name)}</td>
          <td><div class="gbar"><i style="width:${Math.round(r.goals / max * 100)}%"></i><b>${r.goals}</b></div></td>
          <td>${r.top || ''}</td><td>${r.assists || ''}</td><td>${delta(r)}</td></tr>`).join('')}</tbody></table>
    </div></section>`);
  body.appendChild(sec);
  lazyImgs(sec);
  $('#copy-sum', sec).onclick = async () => {
    const text = summaryText(S.session, s);
    try { await navigator.clipboard.writeText(text); toast(t('sum.copied')); }
    catch (e) { prompt(t('sum.copyManual'), text); }
  };
  sec.querySelector('[data-play]')?.addEventListener('click', e => openPreview(e.currentTarget.dataset.play, () => renderWeek()));
  sec.querySelectorAll('tbody tr').forEach(tr => tr.onclick = () => go('players', { person: tr.dataset.name, personWeek: S.session, personStars: 0, sel: null }));
}

function renderHighlights(body) {
  body.innerHTML = '';
  renderSummary(body);
  const rest = el('<div></div>');
  body.appendChild(rest);
  renderPlayerExports(rest);
}

function renderPlayerExports(body) {
  const goals = weekClips().filter(c => c.label === 'goal' || bucket(c) === 'goal');
  const byName = {};
  for (const c of goals) if (c.scorer) (byName[c.scorer] = byName[c.scorer] || []).push(c);
  const names = Object.keys(byName).sort((a, b) => byName[b].length - byName[a].length);
  const unnamed = goals.filter(c => !c.scorer).length;
  body.innerHTML = `<div class="section-h"><h2>${t('hl.title')}</h2><span class="sub">${t('hl.sub')}</span></div>
    ${unnamed ? `<p style="color:var(--clock);margin:-4px 0 14px">${t('hl.unnamed', { n: unnamed })} <button class="btn small" id="to-names">${t('step2.t')}</button></p>` : ''}
    <div class="people">${names.map(n => personCard(n, byName[n], true)).join('')}</div>
    ${names.length ? `<div class="dock"><span class="what">${t('hl.everyone', { n: names.reduce((s, n) => s + byName[n].length, 0), p: names.length })}</span>
      <span class="spacer"></span><button class="btn primary" id="export-all">${UPLOADS ? t('export.download') : t('export.folder')}</button><span class="msg" id="export-msg"></span></div>` : ''}`;
  $('#to-names')?.addEventListener('click', () => { S.step = 2; renderWeek(); });
  body.querySelectorAll('.person').forEach(b => b.onclick = () => go('players', { person: b.dataset.name, personWeek: S.session, personStars: 0, sel: null }));
  $('#export-all')?.addEventListener('click', () => exportClips(names.flatMap(n => sortBest(byName[n]).map(c => c.path)),
    { group: true, name: fmtDate(S.session), msg: $('#export-msg') }));
  lazyImgs(body);
}

// ================================================================ PLAYERS
const effStars = c => c.stars ?? c.ai_stars ?? 0;
const sortBest = list => [...list].sort((a, b) => effStars(b) - effStars(a) || dateOf(b).localeCompare(dateOf(a)) || a.path.localeCompare(b.path));

function playerGoals() {
  const by = {};
  for (const c of S.clips) if (c.label === 'goal' && c.scorer) (by[c.scorer] = by[c.scorer] || []).push(c);
  return by;
}

function personCard(name, goals, weekOnly) {
  const best = sortBest(goals)[0];
  const weeks = new Set(goals.map(dateOf)).size;
  const top = goals.filter(c => effStars(c) >= 4).length;
  return `<button class="person" data-name="${esc(name)}">
    <img data-src="${cropUrl(best.path)}" alt="">
    <div class="who"><div><div class="nm">${esc(name)}</div>
      <div class="meta">${weekOnly ? t('people.weekMeta', { top }) : t(weeks === 1 ? 'people.meta1' : 'people.meta', { w: weeks, top })}</div></div>
      <span class="clock small">${goals.length}</span></div></button>`;
}

function renderPeople() {
  const by = playerGoals();
  const names = Object.keys(by).sort((a, b) => by[b].length - by[a].length || a.localeCompare(b));
  setTitle(t('people.title'), t('people.sub', { n: names.length }));
  VIEW.innerHTML = `<div class="filters"><input class="field" id="people-q" placeholder="${t('people.search')}" style="max-width:320px"></div>
    <div class="people" id="people"></div>
    ${names.length ? '' : `<div class="empty-state"><h2>${t('people.noneTitle')}</h2><p>${t('people.noneText')}</p></div>`}`;
  const grid = $('#people'), q = $('#people-q');
  const fill = () => {
    const s = q.value.trim().toLowerCase();
    grid.innerHTML = names.filter(n => !s || n.toLowerCase().includes(s)).map(n => personCard(n, by[n], false)).join('');
    grid.querySelectorAll('.person').forEach(b => b.onclick = () => go('players', { person: b.dataset.name, personWeek: 'all', personStars: 0, sel: null }));
    lazyImgs(grid);
  };
  q.oninput = fill;
  fill();
}

function personList() {
  const all = playerGoals()[S.person] || [];
  return sortBest(all.filter(c => (S.personWeek === 'all' || dateOf(c) === S.personWeek) && effStars(c) >= S.personStars));
}

function renderPerson() {
  const all = playerGoals()[S.person] || [];
  const list = personList();
  if (!(S.sel instanceof Set)) S.sel = new Set(list.map(c => c.path));
  setTitle(t('people.title'));
  const weeks = [...new Set(all.map(dateOf))].sort().reverse();
  const best = sortBest(all)[0];
  VIEW.innerHTML = `
    <button class="btn ghost small" id="back" style="margin-bottom:12px">← ${t('people.all')}</button>
    <div class="player-head">${best ? `<img src="${cropUrl(best.path)}" alt="">` : ''}
      <div><h2>${esc(S.person)}</h2><div style="color:var(--fog)">${t(weeks.length === 1 ? 'person.sub1' : 'person.sub', { n: all.length, w: weeks.length })}</div></div>
      <span class="spacer"></span><button class="btn small" id="rename">${t('rename')}</button></div>
    <div class="filters">
      <select id="pw"><option value="all">${t('person.allWeeks')}</option>${weeks.map(w => `<option value="${w}">${esc(fmtDate(w))}</option>`).join('')}</select>
      <select id="ps"><option value="0">${t('person.anyStars')}</option><option value="3">★★★ +</option><option value="4">★★★★ +</option><option value="5">★★★★★</option></select>
      <span class="spacer"></span>
      <button class="btn ghost small" id="sel-all">${t('select.all')}</button><button class="btn ghost small" id="sel-none">${t('select.none')}</button>
    </div>
    <p style="color:var(--fog);margin:0 0 12px">${t('person.hint')}</p>
    <div class="grid" id="pgrid">${list.map((c, i) => `<button class="tile selectable${S.sel.has(c.path) ? ' sel' : ''}" data-path="${esc(c.path)}">
        <img data-src="${thumbUrl(c.path)}" alt=""><span class="check-box"></span>
        <span class="badge stars">${'★'.repeat(effStars(c))}${c.stars == null && c.ai_stars ? ' AI' : ''}</span>
        <div class="cap"><span>${i + 1}. ${esc(fmtDate(dateOf(c)))}</span><span data-play style="color:var(--chalk)">▶</span></div></button>`).join('')}</div>
    ${list.length ? '' : `<div class="empty-state"><p>${t('person.noneMatch')}</p></div>`}
    <div class="dock"><span class="what" id="sel-count"></span>
      <label><input type="checkbox" id="numbered" ${S.numbered ? 'checked' : ''}> ${t('export.numbered')}</label>
      <span class="spacer"></span><span class="msg" id="export-msg"></span>
      <button class="btn primary" id="export">${UPLOADS ? t('export.download') : t('export.folder')}</button></div>`;
  $('#pw').value = S.personWeek; $('#ps').value = String(S.personStars);
  const refreshCount = () => {
    const n = list.filter(c => S.sel.has(c.path)).length;
    $('#sel-count').textContent = t('select.count', { n });
    $('#export').disabled = !n;
  };
  refreshCount();
  $('#back').onclick = () => go('players', { person: null });
  $('#pw').onchange = e => { S.personWeek = e.target.value; S.sel = null; renderPerson(); };
  $('#ps').onchange = e => { S.personStars = +e.target.value; S.sel = null; renderPerson(); };
  $('#sel-all').onclick = () => { S.sel = new Set(list.map(c => c.path)); renderPerson(); };
  $('#sel-none').onclick = () => { S.sel = new Set(); renderPerson(); };
  $('#numbered').onchange = e => { S.numbered = e.target.checked; };
  $('#pgrid').onclick = e => {
    const tile = e.target.closest('.tile');
    if (!tile) return;
    if (e.target.closest('[data-play]')) return openPreview(tile.dataset.path, () => renderPerson());
    S.sel.has(tile.dataset.path) ? S.sel.delete(tile.dataset.path) : S.sel.add(tile.dataset.path);
    tile.classList.toggle('sel');
    refreshCount();
  };
  $('#export').onclick = () => exportClips(list.filter(c => S.sel.has(c.path)).map(c => c.path),
    { numbered: S.numbered, name: S.person, msg: $('#export-msg') });
  $('#rename').onclick = async () => {
    const name = prompt(t('person.renamePrompt'), S.person);
    if (!name || !name.trim() || name.trim() === S.person) return;
    try { await api('/api/players/name', { name: name.trim(), clips: all.map(c => c.path) }); }
    catch (err) { return toast(t('err.save') + ' ' + err.message); }
    await reload();
    go('players', { person: name.trim(), sel: null });
  };
  lazyImgs(VIEW);
}

// Hosted: a zip download. On your Mac: copies into a folder you choose.
async function exportClips(paths, { numbered = true, group = false, name = '', msg } = {}) {
  if (!paths.length) return;
  const say = s => { if (msg) msg.textContent = s; };
  try {
    if (UPLOADS) {
      say(t('export.preparing'));
      const res = await fetch('/api/export-download', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clips: paths, numbered, group_by_scorer: group, name }),
      });
      if (!res.ok) throw new Error(res.statusText);
      const blob = await res.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `${name || 'shot-clipper'}-highlights.zip`;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
      say(t('export.downloaded', { n: paths.length }));
    } else {
      const pick = await api('/api/pick-folder', { prompt: t('export.pickPrompt') }).catch(() => null);
      let dest = pick && !pick.cancelled ? pick.path : null;
      if (!pick) dest = prompt(t('export.typeFolder'));
      if (!dest) return;
      const r = await api('/api/export-clips', { clips: paths, dest, copy: true, numbered, group_by_scorer: group });
      say(t('export.done', { n: r.exported, dest: r.dest }));
      toast(t('export.done', { n: r.exported, dest: r.dest }));
    }
  } catch (e) { say(t('export.failed') + ' ' + e.message); }
}

// ================================================================ preview sheet
function closeOverlay() { $('#overlay').innerHTML = ''; S.panel = S.view === 'week' && S.step === 1 ? S.panel : null; }
function openPreview(path, onClose) {
  const c = clipBy(path);
  if (!c) return;
  const ov = $('#overlay');
  ov.innerHTML = `<div class="scrim"><div class="sheet" role="dialog" aria-modal="true">
    <div class="sheet-head"><h3>${esc(c.video)} · ${esc(c.shot)}</h3><span class="spacer"></span><button class="btn ghost" data-close>${t('close')} <kbd>Esc</kbd></button></div>
    <div class="check"><div class="stage"><video src="/video/${enc(c.path)}" autoplay loop playsinline controls ${S.muted ? 'muted' : ''}></video></div><div class="panel" id="sheet-panel"></div></div>
  </div></div>`;
  const close = async () => { ov.innerHTML = ''; S.panel = null; await reload(['players']); onClose ? onClose() : render(); };
  $('[data-close]', ov).onclick = close;
  $('.scrim', ov).onclick = e => { if (e.target.classList.contains('scrim')) close(); };
  const draw = () => renderPanel($('#sheet-panel'), c, { after: draw, nav: false });
  draw();
}

// ================================================================ LIBRARY
function renderLibrary() {
  if (!S.session) { setTitle(t('nav.library')); VIEW.innerHTML = `<div class="empty-state"><h2>${t('week.noneTitle')}</h2></div>`; return; }
  const wc = weekClips();
  const f = S.libFilter;
  const match = c => f === 'all' || (f === 'goal' && c.label === 'goal') || (f === 'miss' && c.label === 'no_goal') || (f === 'open' && !isDone(c));
  const list = wc.filter(match);
  setTitle(t('nav.library'), t('lib.sub', { date: fmtDate(S.session), n: wc.length }));
  const chip = (k, n) => `<button class="queue${f === k ? ' on' : ''}" data-f="${k}">${t('lib.' + k)} <b>${n}</b></button>`;
  const videos = [...new Set(list.map(c => c.video))];
  VIEW.innerHTML = `<div class="queues">${chip('all', wc.length)}${chip('goal', wc.filter(c => c.label === 'goal').length)}${chip('miss', wc.filter(c => c.label === 'no_goal').length)}${chip('open', wc.filter(c => !isDone(c)).length)}</div>
    ${videos.map(v => {
      const vc = list.filter(c => c.video === v);
      return `<div class="section-h"><h2 style="font-size:15px;font-family:var(--sans)">${esc(v)}</h2><span class="sub">${t('lib.count', { n: vc.length })}</span></div>
        <div class="grid">${vc.map(c => {
          const b = c.label === 'goal' ? `<span class="badge ${c.stars ? 'stars' : 'goal'}">${c.stars ? '★'.repeat(c.stars) : t('goal')}${c.scorer ? ' · ' + esc(c.scorer) : ''}</span>`
            : c.label === 'no_goal' ? `<span class="badge miss">${t('miss')}</span>` : `<span class="badge open">${t('lib.unchecked')}</span>`;
          return `<button class="tile" data-path="${esc(c.path)}"><img data-src="${thumbUrl(c.path)}" alt="">${b}<div class="cap"><span>${esc(c.shot)}</span></div></button>`;
        }).join('')}</div>`;
    }).join('')}
    ${list.length ? '' : `<div class="empty-state"><p>${t('lib.none')}</p></div>`}`;
  VIEW.querySelectorAll('[data-f]').forEach(b => b.onclick = () => { S.libFilter = b.dataset.f; renderLibrary(); });
  VIEW.querySelectorAll('.tile').forEach(b => b.onclick = () => openPreview(b.dataset.path));
  lazyImgs(VIEW);
}

// ================================================================ ADD VIDEOS
let videoPoll = null;
async function loadVideos() {
  if (!UPLOADS && !S.folder) { S.videos = []; return; }
  try {
    const q = UPLOADS ? '' : '?' + new URLSearchParams({ folder: S.folder });
    S.videos = (await api('/api/v2/videos' + q)).videos || [];
  } catch (e) { S.videos = []; toast(e.message); }
}

function videoState(v) {
  const j = v.job;
  if (j && j.state === 'running') return 'running';
  if (j && j.state === 'queued') return 'queued';
  if (v.clips) return 'ready';
  if (j && j.state === 'error') return 'error';
  return v.calibrated ? 'calibrated' : 'hoop';
}

function renderAdd() {
  setTitle(t('add.title'), UPLOADS ? t('add.subHosted') : t('add.subLocal'));
  const states = S.videos.map(videoState);
  const startable = S.videos.filter((v, i) => states[i] === 'calibrated');
  const needHoop = states.filter(s => s === 'hoop').length;
  VIEW.innerHTML = `
    ${UPLOADS ? `<label class="drop" id="drop"><b style="color:var(--chalk);font-size:15px">${t('add.drop')}</b><span>${t('add.dropHint')}</span>
        <input type="file" id="file" multiple accept="${UPLOAD_EXTS.join(',')}" hidden><span class="btn">${t('add.choose')}</span></label>
        <div id="uploads" style="margin:12px 0"></div>`
      : `<div class="folder-row"><input class="field" id="folder" placeholder="${t('add.folderPh')}" value="${esc(S.folder)}">
        <button class="btn" id="pick">${t('add.chooseFolder')}</button><button class="btn" id="load">${t('add.load')}</button></div>`}
    <div class="section-h"><h2>${t('add.videos')}</h2><span class="sub">${S.videos.length ? t('add.summary', { n: S.videos.length, hoop: needHoop }) : ''}</span>
      <span class="spacer"></span>${startable.length ? `<button class="btn primary" id="start-all">${t('add.startAll', { n: startable.length })}</button>` : ''}</div>
    ${S.videos.length ? `<div class="rows">${S.videos.map((v, i) => videoRow(v, states[i], i)).join('')}</div>`
      : `<div class="empty-state"><p>${UPLOADS ? t('add.noneHosted') : t('add.noneLocal')}</p></div>`}
    <details class="adv"><summary>${t('add.advanced')}</summary>
      <p>${t('add.fpsText')}</p>
      <select id="fps" class="session-pick"><option value="30">${t('add.fps30')}</option><option value="15">${t('add.fps15')}</option></select>
    </details>`;
  $('#fps').value = S.fps;
  $('#fps').onchange = e => { S.fps = e.target.value; localStorage.setItem('v2.fps', S.fps); };
  if (UPLOADS) wireUpload();
  else {
    const setFolder = async (f) => { S.folder = f.trim(); localStorage.setItem('v2.videoFolder', S.folder); await loadVideos(); renderAdd(); };
    $('#load').onclick = () => setFolder($('#folder').value);
    $('#folder').onkeydown = e => { if (e.key === 'Enter') setFolder(e.target.value); };
    $('#pick').onclick = async () => {
      try { const r = await api('/api/pick-folder', { prompt: t('add.pickPrompt') }); if (!r.cancelled) setFolder(r.path); }
      catch (e) { toast(t('add.pickFailed')); $('#folder').focus(); }
    };
  }
  $('#start-all')?.addEventListener('click', async () => { for (const v of startable) await startVideo(v, true); refreshVideos(); });
  VIEW.querySelectorAll('[data-row]').forEach(b => b.onclick = () => rowAction(S.videos[+b.dataset.row], b.dataset.a));
  pollVideos();
}

function videoRow(v, state, i) {
  const j = v.job || {};
  const mins = s => Math.max(1, Math.round(s / 60));
  const status = {
    running: `<div class="status">${t('add.running', { p: j.pct ?? 0 })}${j.eta_s ? ' · ' + t('add.eta', { m: mins(j.eta_s) }) : ''}</div><div class="bar"><i style="width:${j.pct || 0}%"></i></div>`,
    queued: `<div class="status">${t('add.queued', { n: Math.max(0, (j.queue_position || 1) - 1) })}</div>`,
    ready: `<div class="status ready">${t('add.ready', { n: v.clips })}</div>`,
    error: `<div class="status err" title="${esc(j.error || '')}">${t('add.failed')}</div>`,
    calibrated: `<div class="status">${t('add.canStart')}</div>`,
    hoop: `<div class="status need">${t('add.needHoop')}</div>`,
  }[state];
  const action = {
    running: `<button class="btn small" data-row="${i}" data-a="stop">${t('add.stop')}</button>`,
    queued: `<button class="btn small" data-row="${i}" data-a="stop">${t('add.cancel')}</button>`,
    ready: `<button class="btn small primary" data-row="${i}" data-a="open">${t('add.check')}</button>`,
    error: `<button class="btn small" data-row="${i}" data-a="start">${t('add.retry')}</button>`,
    calibrated: `<button class="btn small primary" data-row="${i}" data-a="start">${t('add.start')}</button>`,
    hoop: `<button class="btn small primary" data-row="${i}" data-a="hoop">${t('add.markHoop')}</button>`,
  }[state];
  const extra = state === 'ready' || state === 'calibrated' || state === 'error' ? `<button class="btn ghost small" data-row="${i}" data-a="hoop">${t('add.hoopAgain')}</button>` : '';
  return `<div class="row"><div><div class="nm">${esc(v.name)}</div><div class="meta">${esc(v.folder ? v.folder + ' · ' : '')}${esc(v.size_display)}</div></div>
    <div>${status}</div><div style="display:flex;gap:6px;justify-content:flex-end">${extra}${action}</div></div>`;
}

async function rowAction(v, a) {
  if (a === 'hoop') return openHoop(v);
  if (a === 'start') return startVideo(v);
  if (a === 'stop') {
    try { await api(`/api/process-video/${v.job.id}/cancel`, {}); } catch (e) { toast(e.message); }
    return refreshVideos();
  }
  if (a === 'open') {
    const m = v.name.match(/(20\d{2})(\d{2})(\d{2})[_-]?\d{6}/);
    await reload();
    go('week', { session: m ? `${m[1]}-${m[2]}-${m[3]}` : S.session, step: 1, order: [] });
  }
}

async function startVideo(v, quiet) {
  try {
    await api('/api/process-video', { video_path: v.path, fps: +S.fps || undefined, reuse_detection: false });
    if (!quiet) toast(t('add.started', { name: v.name }));
  } catch (e) { toast(e.message); }
  if (!quiet) refreshVideos();
}

async function refreshVideos() {
  await loadVideos();
  if (S.view === 'add' && !document.querySelector('#overlay .scrim')) renderAdd(); else renderChrome();
}
function pollVideos() {
  clearInterval(videoPoll);
  const busy = S.videos.some(v => v.job && ['queued', 'running'].includes(v.job.state));
  if (!busy) return;
  videoPoll = setInterval(async () => {
    const before = S.videos.filter(v => v.clips).length;
    await refreshVideos();
    if (S.videos.filter(v => v.clips).length > before) reload(['clips', 'players']);
    if (!S.videos.some(v => v.job && ['queued', 'running'].includes(v.job.state))) clearInterval(videoPoll);
  }, 4000);
}

// hoop: drag a box around the rim on one frame of the video
function openHoop(v) {
  const ov = $('#overlay');
  ov.innerHTML = `<div class="scrim"><div class="sheet" role="dialog" aria-modal="true">
    <div class="sheet-head"><h3>${t('hoop.title')}</h3><span class="spacer"></span><button class="btn ghost" data-close>${t('close')}</button></div>
    <p style="color:var(--fog);margin:0 0 12px">${t('hoop.text')}</p>
    <div class="hoop-wrap" id="hw"><img id="hf" src="/api/calibrate-frame?${new URLSearchParams({ video: v.path, _: Date.now() })}" alt=""><div class="hoop-box" id="hb" hidden></div></div>
    <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px;align-items:center">
      <span id="hmsg" style="color:var(--fog);margin-right:auto"></span>
      <button class="btn" id="hsave" disabled>${t('hoop.save')}</button>
      <button class="btn primary" id="hgo" disabled>${t('hoop.saveStart')}</button></div></div></div>`;
  const wrap = $('#hw'), box = $('#hb'), img = $('#hf');
  let start = null, rect = null;
  const pos = e => { const r = wrap.getBoundingClientRect(); return { x: Math.min(Math.max(e.clientX - r.left, 0), r.width), y: Math.min(Math.max(e.clientY - r.top, 0), r.height) }; };
  const draw = () => { const x1 = Math.min(rect.x1, rect.x2), y1 = Math.min(rect.y1, rect.y2); Object.assign(box.style, { left: x1 + 'px', top: y1 + 'px', width: Math.abs(rect.x2 - rect.x1) + 'px', height: Math.abs(rect.y2 - rect.y1) + 'px' }); box.hidden = false; };
  wrap.onpointerdown = e => { e.preventDefault(); wrap.setPointerCapture(e.pointerId); start = pos(e); rect = { x1: start.x, y1: start.y, x2: start.x, y2: start.y }; draw(); };
  wrap.onpointermove = e => { if (!start) return; const p = pos(e); rect.x2 = p.x; rect.y2 = p.y; draw(); };
  wrap.onpointerup = () => { start = null; const ok = rect && Math.abs(rect.x2 - rect.x1) > 4 && Math.abs(rect.y2 - rect.y1) > 4; $('#hsave').disabled = $('#hgo').disabled = !ok; };
  $('[data-close]', ov).onclick = () => { ov.innerHTML = ''; };
  const save = async (andStart) => {
    const r = wrap.getBoundingClientRect();
    const n = [Math.min(rect.x1, rect.x2) / r.width, Math.min(rect.y1, rect.y2) / r.height, Math.max(rect.x1, rect.x2) / r.width, Math.max(rect.y1, rect.y2) / r.height];
    $('#hmsg').textContent = t('hoop.saving');
    try {
      await api('/api/save-calibration', { video: v.path, hoop_bbox_norm: n, frame_width: img.naturalWidth, frame_height: img.naturalHeight });
    } catch (e) { $('#hmsg').textContent = e.message; return; }
    ov.innerHTML = '';
    if (andStart) await startVideo(v); else { toast(t('hoop.saved')); refreshVideos(); }
  };
  $('#hsave').onclick = () => save(false);
  $('#hgo').onclick = () => save(true);
}

// hosted uploads go straight to storage with a signed URL, one at a time
const uploads = [];
function wireUpload() {
  const drop = $('#drop'), file = $('#file');
  const add = files => {
    for (const f of files) if (UPLOAD_EXTS.some(x => f.name.toLowerCase().endsWith(x))) uploads.push({ f, pct: 0, state: 'wait' });
    drawUploads(); runUploads();
  };
  file.onchange = () => { add(file.files); file.value = ''; };
  drop.ondragover = e => { e.preventDefault(); drop.classList.add('over'); };
  drop.ondragleave = () => drop.classList.remove('over');
  drop.ondrop = e => { e.preventDefault(); drop.classList.remove('over'); add(e.dataTransfer.files); };
  drawUploads();
}
function drawUploads() {
  const box = $('#uploads');
  if (!box) return;
  const live = uploads.filter(u => u.state !== 'done' || Date.now() - (u.at || 0) < 8000);
  box.innerHTML = live.length ? `<div class="rows">${live.map(u => `<div class="row"><div class="nm">${esc(u.f.name)}</div>
    <div>${u.state === 'up' ? `<div class="status">${t('up.uploading', { p: u.pct })}</div><div class="bar"><i style="width:${u.pct}%"></i></div>`
      : `<div class="status ${u.state === 'done' ? 'ready' : u.state === 'err' ? 'err' : ''}">${t('up.' + u.state)}</div>`}</div><div></div></div>`).join('')}</div>` : '';
}
let uploading = false;
async function runUploads() {
  if (uploading) return;
  uploading = true;
  for (const u of uploads.filter(x => x.state === 'wait')) {
    u.state = 'up'; drawUploads();
    try {
      const signed = await api('/api/uploads', { filename: u.f.name, content_type: u.f.type || 'video/mp4', size: u.f.size });
      if (signed.duplicate && !confirm(t('up.duplicate', { name: u.f.name }))) { u.state = 'skip'; drawUploads(); continue; }
      await new Promise((resolve, reject) => {
        const x = new XMLHttpRequest();
        x.open('PUT', signed.upload_url);
        x.setRequestHeader('Content-Type', signed.content_type);
        x.upload.onprogress = e => { if (e.lengthComputable) { u.pct = Math.round(e.loaded / e.total * 100); drawUploads(); } };
        x.onload = () => x.status < 300 ? resolve() : reject(new Error(x.status));
        x.onerror = () => reject(new Error('network'));
        x.send(u.f);
      });
      await fetch('/api/uploads/complete', { method: 'POST' }).catch(() => {});
      u.state = 'done'; u.at = Date.now();
    } catch (e) { u.state = 'err'; }
    drawUploads();
    await refreshVideos();
  }
  uploading = false;
}

// ================================================================ wiring
document.querySelectorAll('.nav').forEach(b => b.onclick = () => go(b.dataset.view, b.dataset.view === 'players' ? { person: null } : {}));
document.querySelectorAll('.lang button').forEach(b => b.onclick = () => { lang = b.dataset.lang; localStorage.setItem('shotClipperLang', lang); render(); });
$('#lang-mini').onclick = () => { lang = lang === 'zh' ? 'en' : 'zh'; localStorage.setItem('shotClipperLang', lang); render(); };
$('#session-pick').onchange = e => { S.session = e.target.value; S.order = []; render(); };

(async function start() {
  renderChrome();
  VIEW.innerHTML = `<div class="empty-state"><p>${t('loading')}</p></div>`;
  await Promise.all([reload(), loadVideos()]);
  // open on the step that still has work
  const st = weekStats();
  S.step = st.you ? 1 : st.unnamed ? 2 : 1;
  render();
})();
