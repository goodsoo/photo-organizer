// 하드 사진 정리 화면. 번들러 없는 ES 모듈, 해시 라우팅(#/start #/cleanup #/people #/history).
// API 계약 = 계획서 §6.3 + §13. 모든 요청에 X-Token 헤더.

const $ = (id) => document.getElementById(id);
const view = $('view');

// ---------- 토큰 ----------
const TOKEN_KEY = 'phototidy.token';
let token = '';
try {
  const u = new URL(location.href);
  const t = u.searchParams.get('t');
  if (t) {
    sessionStorage.setItem(TOKEN_KEY, t);
    u.searchParams.delete('t');
    history.replaceState(null, '', u.pathname + u.search + u.hash);
  }
  token = sessionStorage.getItem(TOKEN_KEY) || t || '';
} catch {
  token = new URL(location.href).searchParams.get('t') || '';
}

// ---------- 형식 ----------
const nf = new Intl.NumberFormat('ko-KR');
const n = (v) => nf.format(v ?? 0);
const gb = (b) => {
  if (!b) return '0GB';
  if (b >= 1e9) return `${(b / 1e9).toFixed(1)}GB`;
  return `${Math.max(0.1, b / 1e6).toFixed(b >= 1e8 ? 0 : 1)}MB`;
};
const pad = (v) => String(v).padStart(2, '0');
function when(iso) {
  const d = new Date(iso);
  if (isNaN(d)) return iso || '';
  const now = new Date();
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${hm}`;
  return `${String(d.getFullYear()).slice(2)}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${hm}`;
}
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const base = (rel) => rel.split('/').pop();
const dir = (rel) => rel.split('/').slice(0, -1).join('/');

const REASON_NAME = {
  dup: '완전중복', similar: '비슷한 사진', burst: '연사', blurry: '흐림', blur: '흐림', dark: '어두움',
  screenshot: '스크린샷·문서', claude: 'Claude 판단',
};
const STEP_NAME = { scan: '스캔', meta: '촬영 정보', thumbs: '썸네일', quality: '품질·장면', faces: '얼굴', model: '얼굴 모델 받기' };
const GROUP_REASONS = new Set(['dup', 'similar', 'burst']);

// ---------- API ----------
class ApiError extends Error {
  constructor(status, body) {
    super(body?.error?.message || `요청 실패 (${status})`);
    this.status = status;
    this.code = body?.error?.code;
  }
}
let serverDown = false;
let tokenBad = false;
async function api(path, body) {
  const opt = { headers: { 'X-Token': token } };
  if (body !== undefined) {
    opt.method = 'POST';
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opt);
  } catch (e) {
    serverDown = true;
    renderBand();
    throw new ApiError(0, { error: { code: 'server_down', message: '앱 서버에 연결할 수 없습니다' } });
  }
  serverDown = false;
  tokenBad = res.status === 401;
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, data);
  return data;
}

// 이미지는 <img src> 로는 헤더를 못 붙이니 fetch → blob URL. 동시 6개.
const blobCache = new Map();
const imgQueue = [];
let imgActive = 0;
function loadImg(url) {
  if (blobCache.has(url)) return blobCache.get(url);
  const p = new Promise((resolve, reject) => imgQueue.push({ url, resolve, reject }));
  blobCache.set(url, p);
  pumpImg();
  if (blobCache.size > 800) {
    const [k, v] = blobCache.entries().next().value;
    blobCache.delete(k);
    v.then(URL.revokeObjectURL, () => {});
  }
  return p;
}
function pumpImg() {
  while (imgActive < 6 && imgQueue.length) {
    const job = imgQueue.shift();
    imgActive++;
    fetch(job.url, { headers: { 'X-Token': token } })
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(r.status))))
      .then((b) => job.resolve(URL.createObjectURL(b)))
      .catch((e) => { blobCache.delete(job.url); job.reject(e); })
      .finally(() => { imgActive--; pumpImg(); });
  }
}
function fillImg(img, url) {
  loadImg(url).then((u) => { img.src = u; }, () => { img.alt = '썸네일을 읽지 못함'; });
}

// ---------- 공통 상태 ----------
let S = null; // /api/state
let route = 'start';

async function pollState() {
  try {
    S = await api('/api/state');
  } catch {
    /* serverDown 은 api() 가 표시 */
  }
  renderTop();
  renderBand();
  if (route === 'start') updateStartLive();
}

function renderTop() {
  $('rootPath').textContent = S?.root || '';
  document.querySelectorAll('.tabs a').forEach((a) => {
    if (a.dataset.tab === route) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
}

function renderBand() {
  const band = $('band');
  const text = $('bandText');
  const act = $('bandAction');
  band.classList.remove('problem');
  act.hidden = true;
  act.onclick = null;
  if (tokenBad) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = '<b>이 탭에는 접속 토큰이 없습니다.</b> 터미널에 나온 주소로 다시 여세요.';
    return;
  }
  if (serverDown) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = '<b>앱 서버가 꺼졌습니다.</b> 하드사진정리.command 를 다시 열면 이어서 분석합니다.';
    return;
  }
  if (S?.offline) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = `<b>하드가 빠졌습니다.</b> ${esc(S.offline)}`;
    return;
  }
  const j = S?.job;
  if (!j || !j.step || (!j.running && !j.error && j.done >= j.total)) { band.hidden = true; return; }
  band.hidden = false;
  if (j.error) {
    band.classList.add('problem');
    text.innerHTML = `<b>${esc(STEP_NAME[j.step] || j.step)} 단계에서 멈춤.</b> ${esc(typeof j.error === 'string' ? j.error : j.error.message)}`;
    return;
  }
  const pct = j.total ? Math.min(100, (j.done / j.total) * 100) : 0;
  $('bandFill').style.width = `${pct}%`;
  const unit = j.step === 'model' ? 'MB' : '장';
  text.innerHTML = `${j.running ? '분석 중' : '멈춤'}  <b>${esc(STEP_NAME[j.step] || j.step)}</b> <span class="tnum">${n(j.done)} / ${n(j.total)}${unit}</span>`;
  if (j.step === 'model') text.innerHTML = text.innerHTML.replace('분석 중', '받는 중');
  act.hidden = false;
  if (j.running) {
    act.textContent = '멈추기';
    act.onclick = () => api('/api/cancel', {}).then(pollState).catch(showError);
  } else {
    act.textContent = '이어 하기';
    act.onclick = () => api('/api/analyze', {}).then(pollState).catch(showError);
  }
}

function showError(e) {
  const box = view.querySelector('[data-alert]');
  if (box) {
    box.hidden = false;
    box.textContent = e.message;
  } else {
    alert(e.message);
  }
}

// ---------- 라우팅 ----------
function onRoute() {
  const r = (location.hash.replace(/^#\/?/, '').split('?')[0] || 'start');
  route = ['start', 'cleanup', 'people', 'history'].includes(r) ? r : 'start';
  renderTop();
  $('basket').hidden = route !== 'cleanup';
  closeLoupe();
  ({ start: renderStart, cleanup: renderCleanup, people: renderPeople, history: renderHistory })[route]();
}
window.addEventListener('hashchange', onRoute);

// ================= 시작 =================
let browsePath = '/Volumes';
let scopeDirs = null;

async function renderStart() {
  view.innerHTML = `<div class="start"><h1 style="margin-bottom:16px">정리할 폴더</h1>
    <p class="notice" data-alert role="alert" hidden></p>
    <div id="startBody"><p class="loading">상태를 읽는 중</p></div></div>`;
  if (!S) await pollState();
  if (!S) return;
  if (!S.root) return renderPicker();
  renderRootFixed();
}

async function renderPicker() {
  const body = $('startBody');
  if (!body) return;
  body.innerHTML = '<section class="panel"><p class="loading">폴더 목록을 읽는 중</p></section>';
  let d;
  try {
    d = await api(`/api/dirs?path=${encodeURIComponent(browsePath)}`);
  } catch (e) {
    body.innerHTML = `<section class="panel"><p class="err">${esc(e.message)}</p></section>`;
    return;
  }
  body.innerHTML = `<section class="panel">
    <div class="pathline"><span class="cur">${esc(d.path)}</span>
      ${d.parent ? '<button type="button" class="btn quiet small" id="upBtn">위로</button>' : ''}</div>
    ${d.dirs.length ? `<ul class="dirlist">${d.dirs.map((x) => `<li><button type="button" class="row-btn" data-path="${esc(x.path)}"><span>${esc(x.name)}</span><span class="go">열기</span></button></li>`).join('')}</ul>`
      : '<p class="muted" style="margin:8px 0 16px">하위 폴더 없음</p>'}
    <div class="scope-foot"><button type="button" class="btn primary" id="pickBtn" ${d.path === '/Volumes' ? 'disabled' : ''}>이 폴더로 시작</button></div>
    <p class="err" id="pickErr" role="alert" hidden></p>
  </section>`;
  body.querySelectorAll('.row-btn').forEach((b) => b.addEventListener('click', () => { browsePath = b.dataset.path; renderPicker(); }));
  $('upBtn')?.addEventListener('click', () => { browsePath = d.parent; renderPicker(); });
  $('pickBtn').addEventListener('click', async () => {
    try {
      try {
        await api('/api/root', { path: d.path });
      } catch (e) {
        // /Volumes 밖·다른 맥 LOCK 은 확인 한 번 뒤 다시 (P9)
        if (e.code !== 'needs_confirm' || !confirm(`${e.message}\n\n그래도 이 폴더로 시작할까요?`)) throw e;
        await api('/api/root', { path: d.path, confirm: true });
      }
      S = await api('/api/state');
      renderTop();
      renderRootFixed();
    } catch (e) {
      const p = $('pickErr');
      p.hidden = false;
      p.textContent = e.message;
    }
  });
}

async function renderRootFixed() {
  const body = $('startBody');
  if (!body) return;
  const pf = S.preflight || { warnings: [] };
  const blocks = (pf.warnings || []).filter((w) => w.level === 'block');
  const warns = (pf.warnings || []).filter((w) => w.level !== 'block');
  const fsName = { hfs: 'HFS+', apfs: 'APFS', exfat: 'exFAT', msdos: 'FAT', ntfs: 'NTFS' }[pf.fs] || pf.fs || '알 수 없음';
  body.innerHTML = `<section class="panel">
      <p class="root-big">${esc(S.root)}</p>
      <div class="stack">
        ${pf.writable
          ? `<p class="status">${esc(fsName)} · 쓰기 가능. 분석 기록은 이 하드의 <code>_organizer/</code> 에 저장됩니다.</p>`
          : blocks.length ? '' : `<p class="status bad">${esc(fsName)} · 쓸 수 없음</p>`}
        ${blocks.map((w) => `<p class="status bad">${esc(w.text)}</p>`).join('')}
        ${warns.map((w) => `<p class="status">${esc(w.text)}</p>`).join('')}
      </div>
    </section>
    <section class="panel" id="scopePanel"><h2>범위</h2><p class="loading">폴더를 읽는 중</p></section>`;
  if (!scopeDirs) {
    try {
      scopeDirs = (await api('/api/dirs?path=')).dirs.map((x) => x.name);
    } catch (e) {
      $('scopePanel').innerHTML = `<h2>범위</h2><p class="err">${esc(e.message)}</p>`;
      return;
    }
  }
  const sel = new Set(S.scope || []);
  const box = (name) => `<li><label><input type="checkbox" value="${esc(name)}" ${sel.has(name) ? 'checked' : ''}>${esc(name)}</label></li>`;
  const plain = scopeDirs.filter((x) => !x.startsWith('_'));
  const under = scopeDirs.filter((x) => x.startsWith('_'));
  $('scopePanel').innerHTML = `<h2>범위</h2>
    ${scopeDirs.length ? `${plain.length ? `<ul class="checks">${plain.map(box).join('')}</ul>` : ''}
      ${under.length ? `<ul class="checks">${under.map(box).join('')}</ul>` : ''}`
      : '<p class="muted">이 폴더 아래 하위 폴더가 없습니다.</p>'}
    <div class="scope-foot">
      <button type="button" class="btn primary" id="analyzeBtn">분석 시작</button>
      <span class="muted small tnum" id="scopeNote"></span>
    </div>
    <p class="err" id="scopeErr" role="alert" hidden></p>`;
  $('scopePanel').querySelectorAll('input').forEach((i) => i.addEventListener('change', saveScope));
  $('analyzeBtn').addEventListener('click', startAnalyze);
  updateStartLive();
}

function checkedScope() {
  return [...document.querySelectorAll('#scopePanel input:checked')].map((i) => i.value);
}
let scopeSaving = Promise.resolve();
function saveScope() {
  const include = checkedScope();
  scopeSaving = api('/api/scope', { include }).then((r) => { if (S) S.scope = r.scope ?? include; }).catch((e) => {
    const p = $('scopeErr');
    if (p) { p.hidden = false; p.textContent = e.message; }
  });
  updateStartLive();
}
async function startAnalyze() {
  const btn = $('analyzeBtn');
  if (S?.job?.running) {
    btn.disabled = true;
    try { await api('/api/cancel', {}); } catch (e) { showError(e); }
    return pollState();
  }
  await scopeSaving;
  try {
    btn.disabled = true;
    await api('/api/analyze', {});
    await pollState();
  } catch (e) {
    const p = $('scopeErr');
    p.hidden = false;
    p.textContent = e.message;
  } finally {
    updateStartLive();
  }
}
function updateStartLive() {
  const btn = $('analyzeBtn');
  if (!btn || !S) return;
  const running = !!S.job?.running && S.job.step !== 'model';
  const picked = checkedScope().length;
  btn.textContent = running ? '멈추기' : '분석 시작';
  btn.className = running ? 'btn quiet' : 'btn primary';
  btn.disabled = !running && (!S.preflight?.writable || picked === 0);
  const note = $('scopeNote');
  if (note) note.textContent = running ? '' : picked ? `${n(picked)}개 폴더` : '';
}

// ================= 정리 후보 =================
const C = {
  reason: null, page: 1, data: null, groups: new Map(), cells: [], sel: -1, basket: null, lastBatch: null, seq: 0,
};
// 일괄 대상: 미결정 + 보호 아님 + 일괄 제외(이름 얼굴·xmp 정보·이 사본에만 정보) 아님 — 서버도 같은 규칙으로 거른다
const bulkable = (it) => it.decision === 'none' && !it.protected && !it.no_bulk;

function readCleanupHash() {
  const q = new URLSearchParams(location.hash.split('?')[1] || '');
  C.reason = q.get('reason') || C.reason;
  C.page = parseInt(q.get('page') || '1', 10) || 1;
}
function goCleanup(reason, page) {
  location.hash = `#/cleanup?reason=${encodeURIComponent(reason)}&page=${page}`;
}

async function renderCleanup() {
  readCleanupHash();
  if (!view.querySelector('.cleanup')) {
    view.innerHTML = `<p class="notice" data-alert role="alert" hidden></p>
      <div class="cleanup"><ul class="reasons" id="reasonList"></ul><section id="candBody"><p class="loading">후보를 불러오는 중</p></section></div>`;
  }
  refreshBasket();
  const seq = ++C.seq; // 늦게 온 응답(이전 이유·페이지)은 버린다
  let d;
  try {
    d = await api(`/api/candidates?reason=${encodeURIComponent(C.reason || '')}&page=${C.page}`);
  } catch (e) {
    if (seq !== C.seq) return;
    $('candBody').innerHTML = `<p class="err">${esc(e.message)}</p>`;
    return;
  }
  if (route !== 'cleanup' || seq !== C.seq) return;
  C.data = d;
  C.reason = d.reason || C.reason || d.reasons?.[0]?.reason;
  C.page = d.page;
  renderReasons();
  const gids = [...new Set(d.items.map((i) => i.group_id).filter((g) => g != null))];
  C.groups = new Map();
  if (GROUP_REASONS.has(C.reason) && gids.length) {
    $('candBody').innerHTML = '<p class="loading">묶음을 불러오는 중</p>';
    const res = await Promise.allSettled(gids.map((g) => api(`/api/groups/${g}`)));
    if (seq !== C.seq || route !== 'cleanup') return;
    res.forEach((r, k) => { if (r.status === 'fulfilled') C.groups.set(gids[k], r.value); });
  }
  renderCandBody();
}

function renderReasons() {
  const d = C.data;
  const order = ['dup', 'similar', 'burst', 'blurry', 'blur', 'dark', 'screenshot', 'claude'];
  const list = [...d.reasons].sort((a, b) => order.indexOf(a.reason) - order.indexOf(b.reason));
  $('reasonList').innerHTML = list.map((r) => `<li><a href="#/cleanup?reason=${r.reason}&page=1" class="${r.count ? '' : 'zero'}" ${r.reason === C.reason ? 'aria-current="true"' : ''}><span>${esc(REASON_NAME[r.reason] || r.reason)}</span><span class="tnum">${n(r.count)}</span></a></li>`).join('');
}

function renderCandBody() {
  const d = C.data;
  const body = $('candBody');
  const name = REASON_NAME[C.reason] || C.reason;
  const total = d.reasons.find((r) => r.reason === C.reason)?.count ?? d.items.length;
  const allZero = d.reasons.every((r) => !r.count);
  C.cells = [];
  C.sel = -1;
  if (!d.items.length) {
    let msg = `<b>${esc(name)} 후보 없음</b>`;
    if (allZero && !S?.counts?.items) msg = '<b>아직 분석한 사진이 없습니다</b><p style="margin-top:12px"><a class="btn primary" href="#/start">범위 고르기</a></p>';
    else if (allZero) msg = `<b>버릴 후보가 없습니다</b>${S?.job?.running ? '분석이 진행되면 여기에 쌓입니다.' : ''}`;
    if (C.reason === 'claude') msg += 'Claude Code 에서 /photo-tidy 로 판단을 받을 수 있어요.';
    body.innerHTML = `<div class="cand-head"><h1>${esc(name)}</h1></div><div class="empty">${msg}</div>`;
    return;
  }
  const sr = d.score_range;
  const pager = d.pages > 1 ? `<div class="pager">
      <button type="button" class="btn quiet small" id="prevPg" ${d.page <= 1 ? 'disabled' : ''}>이전</button>
      <span>${n(d.page)} / ${n(d.pages)}쪽</span>
      <button type="button" class="btn quiet small" id="nextPg" ${d.page >= d.pages ? 'disabled' : ''}>다음</button></div>` : '';
  const bulk = d.sure ? `<div class="bulk"><button type="button" class="btn quiet small" id="bulkBtn"></button></div>` : '';
  body.innerHTML = `<div class="cand-head"><h1>${esc(name)} <span class="tnum">${n(total)}장</span></h1>
      ${sr ? `<span class="muted tnum">점수 ${sr[1] === sr[0] ? sr[0].toFixed(2) : `${sr[1].toFixed(2)} ~ ${sr[0].toFixed(2)}`}</span>` : ''}<span class="sp"></span>${pager}</div>
    ${bulk}<div id="candGrid" class="${GROUP_REASONS.has(C.reason) ? 'groups' : ''}"></div>`;
  $('prevPg')?.addEventListener('click', () => goCleanup(C.reason, d.page - 1));
  $('nextPg')?.addEventListener('click', () => goCleanup(C.reason, d.page + 1));
  $('bulkBtn')?.addEventListener('click', bulkDrop);

  const grid = $('candGrid');
  if (GROUP_REASONS.has(C.reason)) {
    const seen = new Set();
    for (const it of d.items) {
      const gid = it.group_id;
      if (gid == null || !C.groups.has(gid)) { grid.append(gridOf([it])); continue; }
      if (seen.has(gid)) continue;
      seen.add(gid);
      grid.append(groupBox(C.groups.get(gid)));
    }
  } else {
    grid.append(gridOf(d.items));
  }
  paintBulk();
  if (C.cells.length) select(0, false);
}

function paintBulk() {
  const b = $('bulkBtn');
  if (!b || !C.data) return;
  const k = C.data.items.filter(bulkable).length;
  b.textContent = `이 페이지 미결정 ${n(k)}장 버림`;
  b.disabled = !k;
}

function gridOf(items, group) {
  const g = document.createElement('div');
  g.className = 'grid';
  items.forEach((it) => g.append(cellOf(it, group)));
  return g;
}

function groupBox(grp) {
  const box = document.createElement('div');
  box.className = 'group';
  const kind = grp.kind === 'dup' ? '같은 파일' : grp.kind === 'burst' ? '연사' : '비슷한 사진';
  box.innerHTML = `<div class="group-head"><h2>${kind} <span class="tnum">${n(grp.members.length)}장</span></h2><span class="sp"></span></div>`;
  if (grp.kind === 'dup') {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'btn quiet small';
    b.textContent = '제안대로';
    b.addEventListener('click', () => decideGroup(grp));
    box.querySelector('.group-head').append(b);
  }
  box.append(gridOf(grp.members, grp));
  return box;
}

function cellOf(it, group) {
  const c = document.createElement('div');
  c.className = 'cell';
  c.dataset.id = it.id;
  const isBest = group && group.best === it.id;
  c.innerHTML = `<div class="tile"><img alt=""><span class="mark"></span></div>
    <div class="meta"><span class="name" title="${esc(it.rel)}">${esc(base(it.rel))}</span>${isBest ? '<span class="best">제안</span>' : ''}</div>
    ${group?.kind === 'dup' ? `<div class="folder">${esc(dir(it.rel))}</div>` : ''}
    <div class="decide"><button type="button" class="dbtn" data-st="drop">버림</button><button type="button" class="dbtn" data-st="keep">남김</button></div>`;
  const img = c.querySelector('img');
  fillImg(img, it.thumb || `/thumb/${it.id}?s=320`);
  const idx = C.cells.length;
  C.cells.push({ it, el: c });
  const tile = c.querySelector('.tile');
  tile.title = (it.reasons || []).map((r) => r.detail).filter(Boolean).join('\n');
  tile.addEventListener('click', () => select(idx));
  tile.addEventListener('dblclick', () => { select(idx); openLoupe(); });
  c.querySelectorAll('.dbtn').forEach((b) => b.addEventListener('click', () => {
    select(idx);
    decide([it], it.decision === b.dataset.st ? 'none' : b.dataset.st);
  }));
  paintCell(C.cells[idx]);
  return c;
}

function paintCell(cell) {
  const { it, el } = cell;
  el.classList.toggle('drop', it.decision === 'drop');
  el.classList.toggle('keep', it.decision === 'keep');
  el.querySelector('.mark').textContent = it.decision === 'drop' ? '버림' : it.decision === 'keep' ? '남김' : '';
  el.querySelectorAll('.dbtn').forEach((b) => b.setAttribute('aria-pressed', String(it.decision === b.dataset.st)));
}

function select(i, scroll = true) {
  if (!C.cells.length) return;
  i = Math.max(0, Math.min(C.cells.length - 1, i));
  C.cells[C.sel]?.el.classList.remove('sel');
  C.sel = i;
  const el = C.cells[i].el;
  el.classList.add('sel');
  if (scroll) el.scrollIntoView({ block: 'nearest' });
  if ($('loupe').open) fillLoupe();
}

function allCellsFor(id) {
  return C.cells.filter((c) => c.it.id === id);
}

// 같은 id 가 묶음·목록 양쪽에 있을 수 있어 화면의 모든 사본을 같이 바꾼다
function setDecision(id, state) {
  for (const c of allCellsFor(id)) { c.it.decision = state; paintCell(c); }
}

// 낙관적 반영 → 서버가 실제로 바꾼 ids 로 맞춤(보호·일괄 제외 등으로 빠진 건 원래대로)
async function decideCall(items, state, path, body) {
  const prev = new Map(items.map((it) => [it.id, it.decision]));
  items.forEach((it) => { it.decision = state; setDecision(it.id, state); });
  if ($('loupe').open) fillLoupe();
  clearDone();
  try {
    const r = await api(path, body);
    const ok = new Set(r.ids ?? [...prev.keys()]);
    for (const [id, d] of prev) if (!ok.has(id)) setDecision(id, d);
    for (const id of ok) setDecision(id, state);
    const skipped = prev.size - [...prev.keys()].filter((id) => ok.has(id)).length;
    if (skipped && body.bulk !== undefined) showError(new Error(`${n(skipped)}장은 보호·인물 정보 때문에 일괄에서 빠졌습니다.`));
  } catch (e) {
    for (const [id, d] of prev) setDecision(id, d);
    showError(new Error(`결정을 저장하지 못했습니다. ${e.message}`));
  }
  if ($('loupe').open) fillLoupe();
  paintBulk();
  refreshBasket();
}

function decide(items, state) {
  return decideCall(items, state, '/api/decide', { ids: items.map((it) => it.id), state });
}

function decideGroup(grp) {
  const targets = grp.members.filter((m) => m.id !== grp.best && bulkable(m));
  return decideCall(targets, 'drop', '/api/decide-group', { group_id: grp.id ?? grp.members[0]?.group_id, bulk: true });
}

function bulkDrop() {
  const items = C.data.items.filter(bulkable);
  if (items.length) decideCall(items, 'drop', '/api/decide', { ids: items.map((it) => it.id), state: 'drop', bulk: true });
}

// ---------- 바구니 ----------
let basketTimer = null;
function refreshBasket() {
  clearTimeout(basketTimer);
  basketTimer = setTimeout(async () => {
    try {
      C.basket = await api('/api/basket');
    } catch { return; }
    paintBasket();
  }, 150);
}
function paintBasket() {
  const b = C.basket;
  if (!b) return;
  $('basketCount').innerHTML = `<span class="lbl">버림</span><span class="big">${n(b.count)}장</span><span class="gb">${gb(b.bytes)}</span>`;
  $('moveBtn').disabled = !b.count;
}
function clearDone() {
  if (!$('basketDone').hidden) { $('basketDone').hidden = true; }
}
$('moveBtn').addEventListener('click', async () => {
  let b;
  try { b = await api('/api/basket'); } catch (e) { return showError(e); }
  C.basket = b;
  paintBasket();
  if (!b.count) return;
  $('confirmTitle').textContent = `${n(b.count)}장(${gb(b.bytes)})을 옮깁니다`;
  const rows = [
    ['옮길 곳', `${S?.root ? esc(S.root) + '/' : ''}_삭제예정/`],
    ['함께 옮길 파일', `${n(b.companions)}개 (xmp·라이브 사진 동영상·AAE)`],
  ];
  if (b.edited_count) rows.push(['편집본 포함', `${n(b.edited_count)}개`]);
  if (b.named_faces) rows.push(['이름 붙은 얼굴 있는 사진', `${n(b.named_faces)}장`]);
  if (b.info_only_here_count) rows.push(['이 사본에만 인물·위치 정보', `${n(b.info_only_here_count)}장`]);
  if (b.all_members_dropped_groups) rows.push(['묶음 전원 버림', `${n(b.all_members_dropped_groups)}묶음 — 남는 사진이 없어 이 묶음은 옮기지 않습니다`]);
  if (b.protected_skipped) rows.push(['보호돼 빠진 사진', `${n(b.protected_skipped)}장 (★5·xmp 읽기 실패)`]);
  $('confirmRows').innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
  const willMove = Math.max(0, b.count - (b.group_blocked || 0));   // 묶음 전원 버림은 moves 가 거부
  $('confirmOk').textContent = willMove ? `${n(willMove)}장 옮기기` : '옮길 사진 없음';
  $('confirmOk').disabled = !willMove;
  $('confirmErr').hidden = true;
  $('confirm').dataset.token = b.confirm_token;
  $('confirm').showModal();
  $('confirmCancel').focus();
});
$('confirmCancel').addEventListener('click', () => $('confirm').close());
$('confirmOk').addEventListener('click', async () => {
  $('confirmOk').disabled = true;
  try {
    const r = await api('/api/move', { confirm_token: $('confirm').dataset.token });
    $('confirm').close();
    C.lastBatch = r.batch;
    const done = $('basketDone');
    done.hidden = false;
    done.innerHTML = `<b class="tnum">${n(r.moved)}장 옮김</b>${r.skipped?.length ? `<span class="tnum">건너뜀 ${n(r.skipped.length)}</span>` : ''}
      ${r.moved ? '<button type="button" class="link" id="undoLast">되돌리기</button>' : ''}
      <span class="muted">공간은 <code>_삭제예정/</code> 을 직접 비워야 생깁니다</span>`;
    if (r.moved) $('undoLast').addEventListener('click', () => undoMove(r.batch, true));
    await renderCleanup();
    done.hidden = false;
  } catch (e) {
    $('confirmErr').hidden = false;
    $('confirmErr').textContent = e.message;
    $('confirmOk').disabled = false;
  }
});

async function undoMove(batch, fromBasket) {
  try {
    await api('/api/undo-move', { batch });
  } catch (e) { return showError(e); }
  if (fromBasket) { $('basketDone').hidden = true; renderCleanup(); } else renderHistory();
}

// ---------- 크게 보기 ----------
function openLoupe() {
  if (C.sel < 0 || route !== 'cleanup') return;
  $('loupe').showModal();
  fillLoupe();
}
function closeLoupe() { if ($('loupe').open) $('loupe').close(); }
$('loupeClose').addEventListener('click', closeLoupe);
function fillLoupe() {
  const cell = C.cells[C.sel];
  if (!cell) return;
  const it = cell.it;
  const img = $('loupeImg');
  img.removeAttribute('src');
  fillImg(img, `/photo/${it.id}`);
  $('loupeRel').textContent = it.rel;
  const rows = (it.reasons || []).map((r) => [REASON_NAME[r.reason] || r.reason, `${esc(r.detail || '')} <span class="muted tnum">점수 ${Number(r.score).toFixed(2)}</span>`]);
  if (it.size) rows.push(['용량', gb(it.size)]);
  $('loupeRows').innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join('');
  const dd = $('loupeDecide');
  dd.innerHTML = `<button type="button" class="dbtn" data-st="drop" aria-pressed="${it.decision === 'drop'}">버림</button><button type="button" class="dbtn" data-st="keep" aria-pressed="${it.decision === 'keep'}">남김</button>`;
  dd.querySelectorAll('.dbtn').forEach((b) => b.addEventListener('click', () => decide([it], it.decision === b.dataset.st ? 'none' : b.dataset.st)));
}

// ---------- 키보드 ----------
function rowStep(dirn) {
  const cur = C.cells[C.sel]?.el;
  if (!cur) return;
  const r0 = cur.getBoundingClientRect();
  let best = -1;
  let bestD = Infinity;
  C.cells.forEach((c, i) => {
    const r = c.el.getBoundingClientRect();
    const dy = (r.top - r0.top) * dirn;
    if (dy <= 4) return;
    const d = dy * 4 + Math.abs(r.left - r0.left);
    if (d < bestD) { bestD = d; best = i; }
  });
  if (best >= 0) select(best);
}
document.addEventListener('keydown', (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (route !== 'cleanup' || e.metaKey || e.ctrlKey || e.altKey) return;
  if ($('confirm').open) return;
  const t = e.target;
  if (t instanceof HTMLElement && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName))) return;
  const cell = C.cells[C.sel];
  const k = e.key;
  const code = e.code; // 물리 키 — 한글 자판(ㅌ·ㄴ…)에서도 같은 키
  if (k === ' ' || code === 'Space') {
    if (t instanceof HTMLElement && (t.tagName === 'BUTTON' || t.tagName === 'A')) return; // 버튼 누르기는 통과
    e.preventDefault();
    if ($('loupe').open) closeLoupe(); else openLoupe();
  } else if (k === 'Escape' && $('loupe').open) {
    e.preventDefault();
    closeLoupe();
  } else if (code === 'KeyX') {
    if (cell) decide([cell.it], 'drop');
  } else if (code === 'KeyS') {
    if (cell) decide([cell.it], 'keep');
  } else if (code === 'KeyU') {
    if (cell) decide([cell.it], 'none');
  } else if (code === 'KeyJ' || k === 'ArrowRight') {
    e.preventDefault(); select(C.sel + 1);
  } else if (code === 'KeyK' || k === 'ArrowLeft') {
    e.preventDefault(); select(C.sel - 1);
  } else if (k === 'ArrowDown') {
    e.preventDefault(); if ($('loupe').open) select(C.sel + 1); else rowStep(1);
  } else if (k === 'ArrowUp') {
    e.preventDefault(); if ($('loupe').open) select(C.sel - 1); else rowStep(-1);
  }
});

// ================= 사람 (모델 없음 자리) =================
async function renderPeople() {
  view.innerHTML = `<div class="start"><h1 style="margin-bottom:16px">사람</h1>
    <p class="notice" data-alert role="alert" hidden></p><div id="peopleBody"><p class="loading">인물 목록을 읽는 중</p></div></div>`;
  let d;
  try {
    if (!S) await pollState();
    d = await api('/api/people');
  } catch (e) {
    $('peopleBody').innerHTML = `<p class="err">${esc(e.message)}</p>`;
    return;
  }
  const persons = d.persons || [];
  const downloading = S?.job?.step === 'model' && S.job.running;
  $('peopleBody').innerHTML = `<section class="panel"><h2>xmp 에 적힌 인물</h2>
      ${persons.length ? `<table><thead><tr><th>이름</th><th class="r">사진</th></tr></thead><tbody>
        ${persons.map((p) => `<tr><td>${esc(p.name)}</td><td class="r">${n(p.count)}장</td></tr>`).join('')}</tbody></table>`
        : '<p class="muted">범위 안 xmp 에 인물 이름이 없습니다.</p>'}
    </section>
    <section class="panel"><h2>얼굴 인식</h2>
      ${S?.model_ready
        ? '<p class="status">얼굴 모델 준비됨</p>'
        : `<div class="stack">
            <p class="status">${downloading ? '얼굴 모델을 받는 중' : '얼굴 모델 없음'}</p>
            <p class="small muted">The pretrained models provided with this library are for non-commercial research only<br>
            For open-sourced face recognition models (e.g., buffalo_l package), please contact recognition-oss-pack@insightface.ai for licensing.</p>
            <div><button type="button" class="btn primary" id="modelBtn" ${downloading ? 'disabled' : ''}>모델 받기</button></div>
          </div>`}
    </section>`;
  $('modelBtn')?.addEventListener('click', async () => {
    $('modelBtn').disabled = true;
    try { await api('/api/model/download', {}); await pollState(); renderPeople(); } catch (e) { showError(e); $('modelBtn').disabled = false; }
  });
}

// ================= 기록 =================
async function renderHistory() {
  view.innerHTML = `<div class="start" style="max-width:960px"><h1 style="margin-bottom:16px">기록</h1>
    <p class="notice" data-alert role="alert" hidden></p><div id="histBody"><p class="loading">기록을 읽는 중</p></div></div>`;
  let h;
  try { h = await api('/api/history'); } catch (e) { $('histBody').innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const moveState = { done: '옮김', undone: '되돌림', partial: '일부 되돌림', intent: '진행 중' };
  const moves = h.moves || [];
  const xmp = h.xmp || [];
  const conflicts = h.conflicts || [];
  const rec = h.reconcile || [];
  $('histBody').innerHTML = `
    <section class="panel"><h2>옮긴 묶음</h2>
      ${moves.length ? `<p class="small muted" style="margin-bottom:8px">되돌린 사진의 결정은 미결정으로 바뀝니다.</p>
        <table><thead><tr><th>날짜</th><th class="r">장수</th><th class="r">용량</th><th>상태</th><th></th></tr></thead><tbody>
        ${moves.map((m) => `<tr><td class="tnum">${when(m.at)}</td><td class="r">${n(m.count)}장</td><td class="r">${gb(m.bytes || 0)}</td>
          <td>${moveState[m.state] || esc(m.state)}</td>
          <td class="r">${m.state === 'done' ? `<button type="button" class="btn quiet small" data-undo="${esc(m.batch)}">되돌리기</button>` : ''}</td></tr>`).join('')}
        </tbody></table>` : '<p class="muted">아직 옮긴 사진이 없습니다.</p>'}
    </section>
    <section class="panel"><h2>xmp 기록</h2>
      ${xmp.length ? `<table><thead><tr><th>날짜</th><th class="r">기록</th><th class="r">새 사이드카</th><th class="r">충돌</th><th>상태</th><th></th></tr></thead><tbody>
        ${xmp.map((x) => `<tr><td class="tnum">${when(x.at)}</td><td class="r">${n(x.written)}장</td><td class="r">${n(x.created || 0)}개</td><td class="r">${n(x.conflicts || 0)}</td>
          <td>${x.state === 'undone' ? '되돌림' : '기록함'}</td>
          <td class="r">${x.state !== 'undone' ? `<button type="button" class="btn quiet small" data-xundo="${esc(x.batch)}">되돌리기</button>` : ''}</td></tr>`).join('')}
        </tbody></table>` : '<p class="muted">아직 xmp 에 기록한 적이 없습니다.</p>'}
    </section>
    ${conflicts.length ? `<section class="panel"><h2>xmp 충돌 <span class="tnum muted">${n(conflicts.length)}</span></h2>
      <p class="small muted" style="margin-bottom:8px">xmp 에 이미 적힌 이름은 바꾸지 않습니다.</p>
      <table><thead><tr><th>사진</th><th>xmp 이름</th><th>앱 이름</th></tr></thead><tbody>
      ${conflicts.map((c) => `<tr><td>${esc(c.rel)}</td><td>${esc(c.xmp_name)}</td><td>${esc(c.app_name)}</td></tr>`).join('')}</tbody></table></section>` : ''}
    ${rec.length ? `<section class="panel"><h2>시작 때 점검에서 맞지 않은 것 <span class="tnum muted">${n(rec.length)}</span></h2>
      <table><thead><tr><th>묶음</th><th>파일</th><th>내용</th></tr></thead><tbody>
      ${rec.map((r) => `<tr><td class="tnum">${esc(r.batch)}</td><td>${esc(r.rel)}</td><td>${esc(r.text || r.kind)}</td></tr>`).join('')}</tbody></table></section>` : ''}`;
  $('histBody').querySelectorAll('[data-undo]').forEach((b) => b.addEventListener('click', () => { b.disabled = true; undoMove(b.dataset.undo, false); }));
  $('histBody').querySelectorAll('[data-xundo]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try { await api('/api/xmp/undo', { batch: b.dataset.xundo }); renderHistory(); } catch (e) { showError(e); b.disabled = false; }
  }));
}

// ---------- 시작 ----------
if (!location.hash) history.replaceState(null, '', '#/start');
onRoute();
pollState();
setInterval(pollState, 1000);
