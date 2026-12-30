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
let bandDismissed = false; // 분석 끝 띠: 정리 후보 탭에 들어가면 접고, 다음 분석이 시작되면 다시 연다

async function pollState() {
  if (quitDone) return;
  try {
    S = await api('/api/state');
  } catch {
    /* serverDown 은 api() 가 표시 */
  }
  renderTop();
  renderBand();
  if (route === 'start') updateStartLive();
  if (route === 'people') updatePeopleLive();
  paintJobLocks();
}

// F14: 분석 중엔 옮기기·xmp 기록·되돌리기를 막는다(서버도 409 job_running). 버림/남김 표시는 그대로 된다.
const analyzing = () => !!(S?.job?.running && S.job.kind === 'analyze');
function paintJobLocks() {
  const busy = analyzing();
  const mb = $('moveBtn');
  if (mb) mb.disabled = busy || !C.basket?.count;
  const why = $('moveWhy');
  if (why) { why.hidden = !busy; why.textContent = busy ? '분석이 끝난 뒤에 옮길 수 있어요' : ''; }
  const xb = $('xmpBtn');
  if (xb) xb.disabled = busy || !(P.preview?.photos);
  const xw = $('xmpWhy');
  if (xw) { xw.hidden = !busy; xw.textContent = busy ? '분석이 끝난 뒤에 기록할 수 있어요' : ''; }
  document.querySelectorAll('[data-undo], [data-xundo]').forEach((b) => {
    if (busy) { b.disabled = true; b.dataset.lock = '1'; b.title = '분석이 끝난 뒤에 되돌릴 수 있어요'; }
    else if (b.dataset.lock) { b.disabled = false; delete b.dataset.lock; b.title = ''; }
  });
}

// 끝내기: 서버를 끄고 LOCK·DB 를 닫는다 → 하드를 빼도 된다.
let quitDone = false;
$('quitBtn').onclick = async () => {
  try {
    await api('/api/quit', {});
    quitDone = true;
    renderBand();
  } catch (e) {
    alert(e.message);
  }
};

function renderTop() {
  $('rootPath').textContent = S?.root || '';
  $('quitBtn').hidden = !S?.can_quit || quitDone;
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
  if (quitDone) {
    band.hidden = false;
    text.innerHTML = '<b>앱을 껐어요.</b> 이제 하드를 빼도 돼요. 다시 쓰려면 사진정리 앱을 여세요. 이 탭은 닫아도 돼요.';
    return;
  }
  if (tokenBad) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = '<b>지난 실행의 탭이에요.</b> 사진정리 앱을 다시 열면 새 탭이 열려요. 이 탭은 닫아도 돼요.';
    return;
  }
  if (serverDown) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = '<b>앱이 꺼져 있어요.</b> 사진정리 앱을 다시 열면 이어서 할 수 있어요.';
    return;
  }
  if (S?.offline) {
    band.hidden = false;
    band.classList.add('problem');
    text.innerHTML = `<b>하드가 빠졌습니다.</b> ${esc(S.offline)}`;
    return;
  }
  const j = S?.job;
  if (j?.running) bandDismissed = false;
  if (j && !j.running && !j.error && j.finished && j.kind === 'analyze') {
    if (route === 'cleanup') bandDismissed = true;
    if (bandDismissed) { band.hidden = true; return; }
    // 분석 끝 — 다음 분석을 시작하기 전까지 남긴다(F6 M1)
    band.hidden = false;
    $('bandFill').style.width = '100%';
    text.innerHTML = `분석 끝 · 후보 <b class="tnum">${n(S.counts?.candidates)}장</b>`;
    if (route !== 'cleanup') {
      act.hidden = false;
      act.textContent = '정리 후보 보기';
      act.onclick = () => { location.hash = '#/cleanup'; };
    }
    return;
  }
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
let pickerOpen = false;   // 루트를 고른 뒤 [다른 폴더 열기] 로 다시 고르는 중(F6 H1)
const SAFE_LINE = '<p class="small muted safe-line">사진은 지우지 않아요. 버림은 <code>_삭제예정/</code> 으로 옮기고 되돌릴 수 있어요.</p>';

async function renderStart() {
  view.innerHTML = `<div class="start"><h1 style="margin-bottom:16px">정리할 폴더</h1>
    <p class="notice" data-alert role="alert" hidden></p>
    <div id="startBody"><p class="loading">상태를 읽는 중</p></div></div>`;
  if (!S) await pollState();
  if (!S) return;
  if (!S.root || pickerOpen) return renderPicker();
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
  const last = S?.last_root;   // 지난번에 고른 루트(있고 지금 연결돼 있을 때만 서버가 내려 줌)
  body.innerHTML = `${last ? `<section class="panel" id="lastRoot">
    <div class="pathline"><span class="muted">지난번:</span> <span class="cur">${esc(last)}</span>
      <button type="button" class="btn primary small" id="lastBtn">이어서 열기</button></div>
  </section>` : ''}<section class="panel">
    <div class="pathline"><span class="cur">${esc(d.path)}</span>
      ${d.parent ? '<button type="button" class="btn quiet small" id="upBtn">위로</button>' : ''}</div>
    ${d.dirs.length ? `<ul class="dirlist">${d.dirs.map((x) => `<li><button type="button" class="row-btn" data-path="${esc(x.path)}"><span>${esc(x.name)}</span><span class="go">열기</span></button></li>`).join('')}</ul>`
      : '<p class="muted" style="margin:8px 0 16px">하위 폴더 없음</p>'}
    <div class="scope-foot"><button type="button" class="btn primary" id="pickBtn" ${d.path === '/Volumes' ? 'disabled' : ''}>이 폴더로 시작</button>
      ${S?.root ? '<button type="button" class="btn quiet" id="pickCancel">취소</button>' : ''}</div>
    <p class="err" id="pickErr" role="alert" hidden></p>
  </section>${SAFE_LINE}`;
  body.querySelectorAll('.row-btn').forEach((b) => b.addEventListener('click', () => { browsePath = b.dataset.path; renderPicker(); }));
  $('upBtn')?.addEventListener('click', () => { browsePath = d.parent; renderPicker(); });
  $('pickBtn').addEventListener('click', () => pickRoot(d.path));
  $('pickCancel')?.addEventListener('click', () => { pickerOpen = false; renderStart(); });
  $('lastBtn')?.addEventListener('click', () => pickRoot(last));
}

async function pickRoot(path) {
  try {
    try {
      await api('/api/root', { path });
    } catch (e) {
      // /Volumes 밖·다른 맥 LOCK 은 확인 한 번 뒤 다시 (P9)
      if (e.code !== 'needs_confirm' || !confirm(`${e.message}\n\n그래도 이 폴더로 시작할까요?`)) throw e;
      await api('/api/root', { path, confirm: true });
    }
    pickerOpen = false;
    scopeDirs = null;                 // 새 루트의 범위 폴더를 다시 읽는다
    C.reason = null;
    C.basket = null;
    S = await api('/api/state');
    renderTop();
    renderBand();
    renderStart();
  } catch (e) {
    const p = $('pickErr');
    if (!p) return showError(e);
    p.hidden = false;
    p.textContent = e.message;
  }
}

async function renderRootFixed() {
  const body = $('startBody');
  if (!body) return;
  const pf = S.preflight || { warnings: [] };
  const blocks = (pf.warnings || []).filter((w) => w.level === 'block');
  const warns = (pf.warnings || []).filter((w) => w.level !== 'block');
  const fsName = { hfs: 'HFS+', apfs: 'APFS', exfat: 'exFAT', msdos: 'FAT', ntfs: 'NTFS' }[pf.fs] || pf.fs || '알 수 없음';
  body.innerHTML = `<section class="panel">
      <div class="pathline root-line"><p class="root-big">${esc(S.root)}</p>
        <button type="button" class="btn small" id="repickBtn">다른 폴더 열기</button></div>
      <div class="stack">
        ${pf.writable
          ? `<p class="status">${esc(fsName)} · 쓰기 가능. <span id="orgNote">${orgNote()}</span></p>`
          : blocks.length ? '' : `<p class="status bad">${esc(fsName)} · 쓸 수 없음</p>`}
        ${blocks.map((w) => `<p class="status bad">${esc(w.text)}</p>`).join('')}
        ${warns.map((w) => `<p class="status">${esc(w.text)}</p>`).join('')}
      </div>
    </section>
    <section class="panel" id="scopePanel"><h2>범위</h2><p class="loading">폴더를 읽는 중</p></section>`;
  $('repickBtn').addEventListener('click', () => {
    pickerOpen = true;
    const up = S.root.split('/').slice(0, -1).join('/');
    browsePath = up.startsWith('/Volumes') ? up : '/Volumes';
    renderStart();
  });
  updateStartLive();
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
function orgNote() {
  return `분석 기록은 ${S?.has_db ? '이' : '분석을 시작하면 이'} 폴더의 <code>_organizer/</code> 에 저장됩니다.`;
}
function updateStartLive() {
  const on = $('orgNote');
  if (on && S) on.innerHTML = orgNote();
  const rp = $('repickBtn');
  if (rp && S) rp.disabled = !!S.job?.running;   // 분석·모델 받기 중엔 루트를 못 바꾼다(서버도 409)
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
    if (allZero && S?.job?.running) msg = '<b>분석 중</b>분석이 진행되면 여기에 쌓입니다.';
    else if (allZero && S?.analyzed) msg = '<b>정리할 후보가 없어요</b>';
    else if (allZero) msg = '<b>아직 분석한 사진이 없습니다</b><p style="margin-top:12px"><a class="btn primary" href="#/start">범위 고르기</a></p>';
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
    <p class="small muted keys">x 버림 · s 남김 · u 미결정 · 스페이스 크게 보기</p>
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
  paintJobLocks();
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
  const blocked = Math.min(b.count, b.group_blocked || 0);
  const willMove = b.count - blocked;   // 묶음 전원 버림은 moves 가 거부 — 제목·줄·버튼 모두 실제로 옮길 장수 기준
  $('confirmTitle').textContent = !willMove ? '옮길 사진이 없습니다'
    : blocked ? `${n(willMove)}장을 옮깁니다` : `${n(willMove)}장(${gb(b.bytes)})을 옮깁니다`;
  const rows = willMove ? [
    ['옮길 곳', `${S?.root ? esc(S.root) + '/' : ''}_삭제예정/`],
    ['함께 옮길 파일', `${n(b.companions)}개 (xmp·라이브 사진 동영상·AAE·RAW·편집본)`],
  ] : [['바구니', `${n(b.count)}장 모두 아래 이유로 옮기지 않습니다`]];
  if (blocked && willMove) rows.push(['빠지는 사진', `바구니 ${n(b.count)}장 중 ${n(blocked)}장`]);
  if (b.edited_count) rows.push(['편집본 포함', `${n(b.edited_count)}개`]);
  if (b.raw_count) rows.push(['RAW 포함', `${n(b.raw_count)}개`]);
  if (b.named_faces) rows.push(['이름 붙은 얼굴 있는 사진', `${n(b.named_faces)}장`]);
  if (b.info_only_here_count) rows.push(['이 사본에만 있는 정보', `${n(b.info_only_here_count)}장 (인물·위치·키워드·RAW·편집본)`]);
  if (b.all_members_dropped_groups) rows.push(['묶음 전원 버림', `${n(b.all_members_dropped_groups)}묶음, 남는 사진이 없어 이 묶음은 옮기지 않습니다`]);
  if (b.protected_skipped) rows.push(['보호돼 빠진 사진', `${n(b.protected_skipped)}장 (★5·xmp 읽기 실패)`]);
  $('confirmRows').innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
  // 무엇을 옮기는지: 썸네일 줄(최대 24장) + 다른 탭의 버림이 섞였으면 한 줄 + 되돌리기 안내(F6 H3)
  const pv = willMove ? (b.preview || []) : [];
  const strip = $('confirmThumbs');
  strip.innerHTML = pv.map((x) => `<span class="cthumb" title="${esc(x.rel)}"><img alt="${esc(base(x.rel))}"></span>`).join('')
    + (b.count > pv.length && pv.length ? `<span class="muted small tnum more">외 ${n(b.count - pv.length)}장</span>` : '');
  strip.querySelectorAll('img').forEach((img, k) => fillImg(img, pv[k].thumb));
  strip.hidden = !pv.length;
  const inTab = (b.reason_counts || {})[C.reason] ?? 0;
  $('confirmOther').hidden = !willMove || !C.reason || inTab >= b.count;
  $('confirmUndo').hidden = !willMove;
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
    const skips = (r.skip_groups || []).map((g) => `<li><span class="tnum">${esc(g.text)} ${n(g.count)}</span>${g.names.length ? ` · ${g.names.map(esc).join(', ')}` : ''}${g.more ? ` <span class="muted">외 ${n(g.more)}</span>` : ''}</li>`).join('');
    done.innerHTML = `<div class="done-line"><b class="tnum">${n(r.moved)}장 옮김</b>${r.skipped?.length ? `<span class="tnum">건너뜀 ${n(r.skipped.length)}</span>` : ''}
      ${r.moved ? '<button type="button" class="link" id="undoLast">되돌리기</button>' : ''}
      <span class="muted">공간은 <code>_삭제예정/</code> 을 직접 비워야 생깁니다</span></div>
      ${skips ? `<ul class="skips small">${skips}</ul>` : ''}`;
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
  $('loupeRel').textContent = base(it.rel);
  $('loupeDir').textContent = dir(it.rel);
  const paint = (info) => {
    if (C.cells[C.sel]?.it !== it) return;   // 그새 다른 사진으로 넘어감
    const rows = (it.reasons || []).map((r) => [REASON_NAME[r.reason] || r.reason, `${esc(r.detail || '')} <span class="muted tnum">점수 ${Number(r.score).toFixed(2)}</span>`]);
    const size = info?.size ?? it.size;
    if (size) rows.push(['용량', gb(size)]);
    if (info?.w && info?.h) rows.push(['해상도', `<span class="tnum">${n(info.w)} × ${n(info.h)}</span>`]);
    if (info?.taken_at) rows.push(['촬영일', `<span class="tnum">${esc(String(info.taken_at).replace('T', ' ').slice(0, 16))}</span>`]);
    if (info?.rating) rows.push(['별점', `★${n(info.rating)}`]);
    const x = info?.xmp || {};
    const xs = [x.named && '인물 이름', x.gps && '위치', x.keywords && '키워드'].filter(Boolean);
    if (xs.length) rows.push(['xmp 정보', xs.join(' · ')]);
    $('loupeRows').innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join('');
  };
  paint(null);
  api(`/api/items/${it.id}`).then(paint, () => {});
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
  const t = e.target;
  // 입력칸 안에서만 한글 조합(isComposing·229)을 존중 — 입력칸 밖 단축키는 e.code(물리 키)로 판정하므로
  // 한글 자판이 켜져 keyCode 가 229 로 와도 X·S·U·J·K·Space 가 그대로 동작한다.
  if (t instanceof HTMLElement && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName))) return;
  if (route !== 'cleanup' || e.metaKey || e.ctrlKey || e.altKey) return;
  if ($('confirm').open) return;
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

// ================= 사람 =================
// 모델 없음: xmp 인물 + 모델 받기(라이선스 원문 두 줄). 모델 있음: 보기 3개(제안 확인·이름 없는 묶음·모르는 얼굴) + 인물 목록.
// 이름 붙이기·확인은 화면에 보이는(빼지 않은) 얼굴 id 만 보낸다. 요청당 60개(서버도 막음) — 넘으면 나눠 보냄.
const FACE_REQ_MAX = 60;
const P = {
  data: null, preview: null, view: 'suggest', ci: 0, out: new Set(), done: new Map(), pick: new Set(),
  liveKey: '', seq: 0, busy: false,
};
const PEOPLE_VIEWS = [['suggest', '제안 확인'], ['clusters', '이름 없는 묶음'], ['unknown', '모르는 얼굴']];

function chunks(arr, k = FACE_REQ_MAX) {
  const out = [];
  for (let i = 0; i < arr.length; i += k) out.push(arr.slice(i, i + k));
  return out;
}
// 청크 중간에 실패하면 앞 청크는 이미 저장됐다 — e.saved 에 그 수를 담고 "앞의 N개만 저장됨" 으로 알린다.
async function assignFaces(ids, personId) {
  let saved = 0;
  for (const part of chunks(ids)) {
    try {
      await api('/api/faces/assign', { face_ids: part, person_id: personId });
    } catch (e) {
      if (!saved) throw e;
      const err = new Error(`앞의 ${saved}개만 저장됨, 나머지 ${ids.length - saved}개는 저장하지 못했습니다. ${e.message}`);
      err.saved = saved;
      throw err;
    }
    saved += part.length;
  }
  return saved;
}
// 묶음 하나에 얼굴이 아주 많아도 한 화면엔 CLUSTER_SHOW 개만(중심에서 먼 순 앞쪽). 나머지는 이름 붙인 뒤 다음 화면에서.
const CLUSTER_SHOW = 60;
function clusterPage(faces, out) {
  const shown = faces.slice(0, CLUSTER_SHOW);
  const kept = shown.filter((f) => !out.has(f.face_id));
  return { shown, kept, total: faces.length, rest: Math.max(0, faces.length - shown.length) };
}
const nfcTrim = (s) => String(s || '').normalize('NFC').trim();

function peopleLiveKey() {
  const j = S?.job || {};
  return `${S?.model_ready ? 1 : 0}|${j.step || ''}|${j.running ? 1 : 0}`;
}
// pollState 가 부른다: 모델 받기·얼굴 분석이 끝나면 다시 그리고, 진행 중이면 진행 한 줄만 갱신.
function updatePeopleLive() {
  const key = peopleLiveKey();
  const typing = document.activeElement?.tagName === 'INPUT' && document.activeElement.value;
  if (P.liveKey && key !== P.liveKey && !typing && !P.busy && !$('xmpDlg')?.open) {
    P.liveKey = key;
    renderPeople();
    return;
  }
  const line = $('peopleProg');
  const j = S?.job;
  if (line && j?.running && (j.step === 'model' || j.step === 'faces')) {
    line.textContent = j.step === 'model' ? `받는 중 ${n(j.done)} / ${n(j.total)}MB` : `얼굴 분석 중 ${n(j.done)} / ${n(j.total)}장`;
  }
}

async function loadPeople() {
  const [d, pv] = await Promise.all([api('/api/people'), api('/api/xmp/preview').catch(() => null)]);
  P.data = d;
  P.preview = pv;
  P.data.clusters = (d.clusters || []).slice().sort((a, b) => b.size - a.size || a.id - b.id);
  P.data.suggestions = (d.suggestions || []).slice().sort((a, b) => (a.score ?? 0) - (b.score ?? 0));
}

async function renderPeople() {
  const seq = ++P.seq;
  if (!view.querySelector('.people')) {
    view.innerHTML = `<div class="people"><div class="page-head"><h1>사람</h1><span class="sp"></span><span id="xmpSlot"></span></div>
      <p class="notice" data-alert role="alert" hidden></p><div id="peopleBody"><p class="loading">인물 목록을 읽는 중</p></div></div>`;
  }
  try {
    if (!S) await pollState();
    await loadPeople();
  } catch (e) {
    if (seq !== P.seq) return;
    $('peopleBody').innerHTML = `<p class="err">${esc(e.message)}</p>`;
    return;
  }
  if (seq !== P.seq || route !== 'people') return;
  P.liveKey = peopleLiveKey();
  const d = P.data;
  const ready = d.model_ready ?? S?.model_ready;
  paintXmpSlot(ready);
  if (!ready) return renderPeopleNoModel();
  renderPeopleModel();
}

function paintXmpSlot(ready) {
  const slot = $('xmpSlot');
  if (!slot) return;
  const pv = P.preview;
  if (!ready || !pv) { slot.innerHTML = ''; return; }
  const k = pv.photos || 0;
  slot.innerHTML = `<span class="muted small tnum">${k ? `기록 대기 사진 ${n(k)}장` : '기록할 이름 없음'}</span>
    <span class="muted small" id="xmpWhy" hidden></span>
    <button type="button" class="btn ${k ? 'primary' : ''}" id="xmpBtn" ${k ? '' : 'disabled'}>xmp 에 기록</button>`;
  $('xmpBtn')?.addEventListener('click', openXmpDialog);
  paintJobLocks();
}

function personsTable(persons, title, emptyText) {
  return `<section class="panel"><h2>${title}</h2>
    ${persons.length ? `<table><thead><tr><th>이름</th><th class="r">사진</th>${persons.some((p) => p.suggested) ? '<th class="r">확인 대기</th>' : ''}</tr></thead><tbody>
      ${persons.map((p) => `<tr><td>${esc(p.name)}</td><td class="r">${n(p.count)}장</td>${persons.some((x) => x.suggested) ? `<td class="r">${p.suggested ? `${n(p.suggested)}개` : ''}</td>` : ''}</tr>`).join('')}</tbody></table>`
      : `<p class="muted">${emptyText}</p>`}
  </section>`;
}

function renderPeopleNoModel() {
  const d = P.data;
  const j = S?.job;
  const downloading = j?.step === 'model' && j.running;
  const lic = (d.license_lines && d.license_lines.length ? d.license_lines : [
    'The pretrained models provided with this library are for non-commercial research only',
    'For open-sourced face recognition models (e.g., buffalo_l package), please contact recognition-oss-pack@insightface.ai for licensing.',
  ]).map(esc).join('<br>');
  const xmpPersons = (d.persons || []).filter((p) => p.source === 'xmp');
  $('peopleBody').innerHTML = `${personsTable(xmpPersons, 'xmp 에 적힌 인물', '범위 안 xmp 에 인물 이름이 없습니다.')}
    <section class="panel"><h2>얼굴 인식</h2>
      <div class="stack">
        <p class="status">${downloading ? '얼굴 모델을 받는 중' : j?.step === 'model' && j.error ? '모델을 받지 못함' : '얼굴 모델 없음'}</p>
        <p>얼굴 인식 모델(약 280MB)을 이 맥에 받아요. 아래는 모델 제작자의 사용 조건 원문입니다.</p>
        <p class="lic">${lic}</p>
        <div class="row-gap"><button type="button" class="btn primary" id="modelBtn" ${downloading ? 'disabled' : ''}>모델 받기</button>
          <span class="muted small tnum" id="peopleProg">${downloading ? `받는 중 ${n(j.done)} / ${n(j.total)}MB` : ''}</span></div>
      </div>
    </section>`;
  $('modelBtn')?.addEventListener('click', async () => {
    $('modelBtn').disabled = true;
    try { await api('/api/model/download', {}); await pollState(); } catch (e) { showError(e); $('modelBtn').disabled = false; }
  });
}

async function startFaceAnalyze() {
  try {
    await api('/api/analyze', { steps: ['faces'] });
    await pollState();
  } catch (e) { showError(e); }
}

function renderPeopleModel() {
  const d = P.data;
  const j = S?.job;
  const facesRunning = j?.running && j.step === 'faces';
  const otherRunning = j?.running && !facesRunning;
  const counts = {
    suggest: d.suggestions.filter((g) => !P.done.has(g.face_id)).length,
    clusters: d.clusters.length,
    unknown: d.unknown_count ?? (d.unknown_faces || []).length,
  };
  if (!PEOPLE_VIEWS.some(([k]) => k === P.view)) P.view = 'suggest';
  const notes = [d.accuracy_note || '제안 정확도: 아직 검증 안 됨'];
  if (d.rotated_excluded) notes.push(`회전된 사진 ${n(d.rotated_excluded)}장은 견본에서 제외`);
  const analyzeRow = `<div class="row-gap">
      <button type="button" class="btn ${d.faces_total ? '' : 'primary'}" id="faceAnalyzeBtn" ${j?.running ? 'disabled' : ''}>얼굴 분석</button>
      <span class="muted small tnum" id="peopleProg">${facesRunning ? `얼굴 분석 중 ${n(j.done)} / ${n(j.total)}장` : otherRunning ? '다른 작업이 끝나면 할 수 있습니다' : d.faces_total ? `찾은 얼굴 ${n(d.faces_total)}개` : ''}</span></div>`;
  if (!d.faces_total) {
    $('peopleBody').innerHTML = `<section class="panel"><h2>얼굴 인식</h2><div class="stack">
        <p class="status">얼굴 모델 준비됨 · 아직 얼굴을 찾지 않았습니다</p>${analyzeRow}</div></section>
      ${personsTable((d.persons || []).filter((p) => p.source === 'xmp'), 'xmp 에 적힌 인물', '범위 안 xmp 에 인물 이름이 없습니다.')}`;
    $('faceAnalyzeBtn').addEventListener('click', startFaceAnalyze);
    return;
  }
  $('peopleBody').innerHTML = `
    <nav class="ptabs" aria-label="보기">${PEOPLE_VIEWS.map(([k, label]) => `<button type="button" data-v="${k}" ${P.view === k ? 'aria-current="true"' : ''}>${label} <span class="tnum">${n(counts[k])}</span></button>`).join('')}</nav>
    <p class="small muted notes">${notes.map(esc).join(' · ')}</p>
    <section class="panel" id="pview"></section>
    ${personsTable(d.persons || [], '인물', '아직 이름 붙은 인물이 없습니다.')}
    <section class="panel"><h2>얼굴 분석</h2>${analyzeRow}</section>`;
  $('peopleBody').querySelectorAll('.ptabs button').forEach((b) => b.addEventListener('click', () => {
    P.view = b.dataset.v;
    P.pick.clear();
    renderPeopleModel();
  }));
  $('faceAnalyzeBtn').addEventListener('click', startFaceAnalyze);
  ({ suggest: renderSuggest, clusters: renderClusters, unknown: renderUnknown })[P.view]();
}

function faceCell(fid, { caption = '', sub = '', buttons = [], state = '' } = {}) {
  const c = document.createElement('div');
  c.className = `face ${state}`;
  c.dataset.fid = fid;
  c.innerHTML = `<div class="ftile"><img alt=""><span class="mark"></span></div>
    ${caption || sub ? `<div class="fmeta"><span class="fname">${esc(caption)}</span><span class="muted tnum">${esc(sub)}</span></div>` : ''}
    ${buttons.length ? `<div class="decide">${buttons.map(([k, label]) => `<button type="button" class="dbtn" data-k="${k}">${label}</button>`).join('')}</div>` : ''}`;
  fillImg(c.querySelector('img'), `/face/${fid}`);
  return c;
}

// ---------- 제안 확인 ----------
function renderSuggest() {
  const box = $('pview');
  const all = P.data.suggestions;
  const visible = all.slice(0, FACE_REQ_MAX);
  if (!all.length) {
    box.innerHTML = `<div class="empty"><b>확인할 제안 없음</b>${P.data.clusters.length ? `이름 없는 묶음 ${n(P.data.clusters.length)}개가 남았습니다.` : ''}</div>`;
    return;
  }
  const open = visible.filter((g) => !P.done.has(g.face_id));
  box.innerHTML = `<div class="group-head"><h2>제안 <span class="tnum">${n(all.length)}개</span>${all.length > visible.length ? ` <span class="muted small">중 ${n(visible.length)}개 표시</span>` : ''}</h2><span class="sp"></span>
      <button type="button" class="btn small" id="sugAll" ${open.length ? '' : 'disabled'}>보이는 제안 ${n(open.length)}개 모두 맞음</button></div>
    <p class="small muted" style="margin-bottom:12px">확신이 낮은 제안부터 보입니다.</p>
    <div class="fgrid" id="sugGrid"></div>`;
  const grid = $('sugGrid');
  for (const g of visible) {
    const st = P.done.get(g.face_id);
    const c = faceCell(g.face_id, { caption: g.name, sub: g.score != null ? Number(g.score).toFixed(2) : '', buttons: [['ok', '맞음'], ['no', '아님']], state: st || '' });
    paintFaceMark(c, st);
    c.querySelectorAll('.dbtn').forEach((b) => b.addEventListener('click', () => decideSuggest([g], b.dataset.k)));
    grid.append(c);
  }
  $('sugAll').addEventListener('click', () => decideSuggest(visible.filter((g) => !P.done.has(g.face_id)), 'ok'));
}

function paintFaceMark(c, st) {
  c.classList.toggle('ok', st === 'ok');
  c.classList.toggle('no', st === 'no');
  c.querySelector('.mark').textContent = st === 'ok' ? '맞음' : st === 'no' ? '아님' : '';
  c.querySelectorAll('.dbtn').forEach((b) => { b.setAttribute('aria-pressed', String(b.dataset.k === st)); b.disabled = !!st; });
}

async function decideSuggest(list, kind) {
  if (!list.length || P.busy) return;
  P.busy = true;
  const byPerson = new Map();
  for (const g of list) {
    if (!byPerson.has(g.person_id)) byPerson.set(g.person_id, []);
    byPerson.get(g.person_id).push(g.face_id);
  }
  try {
    for (const [pid, ids] of byPerson) {
      for (const part of chunks(ids)) await api(kind === 'ok' ? '/api/faces/assign' : '/api/faces/reject', { face_ids: part, person_id: pid });
      ids.forEach((id) => P.done.set(id, kind));
    }
  } catch (e) {
    showError(new Error(`저장하지 못했습니다. ${e.message}`));
  } finally {
    P.busy = false;
  }
  // 한 화면을 다 처리했으면 새 목록을 받는다(처리한 건 서버 목록에서 빠짐)
  const vis = P.data.suggestions.slice(0, FACE_REQ_MAX);
  if (vis.every((g) => P.done.has(g.face_id))) { P.done.clear(); return renderPeople(); }
  // 화면의 제안 격자는 그대로 두고(맞음·아님 표시 유지) 인물 장수·모르는 얼굴만 새로
  try {
    const d = await api('/api/people');
    Object.assign(P.data, { persons: d.persons, unknown_faces: d.unknown_faces, unknown_count: d.unknown_count });
  } catch { /* 다음 새로고침 때 맞춰짐 */ }
  if (route !== 'people' || P.view !== 'suggest') return;
  renderPeopleModel();
  refreshXmpSlot();
}

async function refreshXmpSlot() {
  try { P.preview = await api('/api/xmp/preview'); } catch { return; }
  paintXmpSlot(true);
}

// ---------- 이름 없는 묶음 ----------
function renderClusters() {
  const box = $('pview');
  const cl = P.data.clusters;
  if (!cl.length) {
    const u = P.data.unknown_count || 0;
    box.innerHTML = `<div class="empty"><b>이름 없는 묶음 없음</b>${u ? `모르는 얼굴 ${n(u)}개는 묶을 만큼 같은 얼굴이 없습니다.` : ''}</div>`;
    return;
  }
  P.ci = Math.max(0, Math.min(cl.length - 1, P.ci));
  const c = cl[P.ci];
  const pg = clusterPage(c.faces, P.out);
  const kept = pg.kept;
  const cnt = pg.rest ? `얼굴 ${n(pg.total)}개 중 ${n(pg.shown.length)}개` : `얼굴 ${n(kept.length)}개`;
  box.innerHTML = `<div class="group-head"><h2>묶음 <span class="tnum">${n(P.ci + 1)} / ${n(cl.length)}</span> <span class="muted tnum" style="font-weight:400">${cnt}</span></h2><span class="sp"></span>
      <button type="button" class="btn small" id="cPrev" ${P.ci ? '' : 'disabled'}>이전</button>
      <button type="button" class="btn small" id="cNext" ${P.ci < cl.length - 1 ? '' : 'disabled'}>다음</button></div>
    <p class="small muted" style="margin-bottom:12px">중심에서 먼 얼굴부터 보입니다. 다른 사람이면 빼세요.${pg.rest ? ` 이름은 보이는 얼굴에만 붙고, 나머지 ${n(pg.rest)}개는 다음 화면에 나옵니다.` : ''}</p>
    <div class="fgrid" id="clGrid"></div>
    <div id="nameBar"></div>`;
  const grid = $('clGrid');
  for (const f of pg.shown) {
    const out = P.out.has(f.face_id);
    const cell = faceCell(f.face_id, { buttons: [['out', out ? '뺌' : '빼기']], state: out ? 'out' : '' });
    cell.querySelector('.mark').textContent = out ? '뺌' : '';
    const b = cell.querySelector('.dbtn');
    b.disabled = out;
    b.setAttribute('aria-pressed', String(out));
    b.addEventListener('click', () => removeFace(f.face_id));
    grid.append(cell);
  }
  $('cPrev').addEventListener('click', () => { P.ci--; renderClusters(); });
  $('cNext').addEventListener('click', () => { P.ci++; renderClusters(); });
  nameBar($('nameBar'), () => clusterPage(c.faces, P.out).kept.map((f) => f.face_id), afterNamed);
}

async function removeFace(fid) {
  try {
    await api('/api/faces/remove', { face_ids: [fid] });
    P.out.add(fid);
  } catch (e) { return showError(e); }
  const keepFocus = document.activeElement?.id === 'nameIn';
  renderClusters();
  if (keepFocus) $('nameIn')?.focus();
}

async function afterNamed() {
  P.out.clear();
  P.pick.clear();
  await renderPeople(); // 이름 붙인 묶음은 목록에서 빠지니 같은 순번이 다음 묶음
  if (P.view === 'clusters' || P.view === 'unknown') $('nameIn')?.focus();
}

// 이름 입력 줄: 기존 인물 자동완성(datalist). Enter = 정확히 일치하면 그 인물에 합침, 아니면 "새 사람 만들기" 한 줄 확인.
function nameBar(host, getIds, done) {
  const persons = P.data.persons || [];
  host.innerHTML = `<div class="namebar">
      <label for="nameIn">이름</label>
      <input id="nameIn" type="text" list="personNames" autocomplete="off" spellcheck="false">
      <datalist id="personNames">${persons.map((p) => `<option value="${esc(p.name)}"></option>`).join('')}</datalist>
      <button type="button" class="btn" id="nameOk">이름 붙이기</button>
      <span class="muted small tnum" id="nameCount"></span>
    </div>
    <p class="small" id="nameHint" aria-live="polite"></p>
    <div class="namecreate" id="nameCreate" hidden></div>`;
  const inp = $('nameIn');
  const hint = $('nameHint');
  const count = () => {
    const k = getIds().length;
    $('nameCount').textContent = k ? `얼굴 ${n(k)}개` : '';
    $('nameOk').disabled = !k;
  };
  count();
  const exact = () => {
    const v = nfcTrim(inp.value);
    return v ? persons.find((p) => p.name.normalize('NFC') === v) : null;
  };
  inp.addEventListener('input', () => {
    $('nameCreate').hidden = true;
    const p = exact();
    hint.textContent = p ? `${p.name}(사진 ${n(p.count)}장)에 합칩니다` : '';
  });
  const submit = async () => {
    const v = nfcTrim(inp.value);
    const ids = getIds();
    if (!v || !ids.length || P.busy) return;
    const p = exact();
    if (p) return commit(p.id, ids);
    const box = $('nameCreate');
    box.hidden = false;
    box.innerHTML = `<span>새 사람 ‘${esc(v)}’ 만들기</span>
      <button type="button" class="btn primary small" id="createOk">만들기</button>
      <button type="button" class="btn small" id="createNo">취소</button>`;
    $('createNo').addEventListener('click', () => { box.hidden = true; inp.focus(); });
    $('createOk').addEventListener('click', async () => {
      try {
        const r = await api('/api/person', { name: v });
        await commit(r.id, getIds());
      } catch (e) { showError(e); }
    });
    $('createOk').focus();
  };
  const commit = async (pid, ids) => {
    P.busy = true;
    $('nameOk').disabled = true;
    try {
      await assignFaces(ids, pid);
    } catch (e) {
      P.busy = false;
      $('nameOk').disabled = false;
      if (e.saved) {                                    // 일부는 저장됨 — 화면을 새로 그리고 알린다
        await done();
        return showError(e);
      }
      return showError(new Error(`이름을 붙이지 못했습니다. ${e.message}`));
    }
    P.busy = false;
    await done();
  };
  inp.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return; // 한글 조합 중 Enter 는 조합 끝내기용
    if (e.key === 'Enter') { e.preventDefault(); submit(); }
    if (e.key === 'Escape') { inp.value = ''; hint.textContent = ''; $('nameCreate').hidden = true; }
  });
  $('nameOk').addEventListener('click', submit);
  host.refreshCount = count;
}

// ---------- 모르는 얼굴 ----------
function renderUnknown() {
  const box = $('pview');
  const list = P.data.unknown_faces || [];
  const total = P.data.unknown_count ?? list.length;
  if (!list.length) {
    box.innerHTML = '<div class="empty"><b>모르는 얼굴 없음</b></div>';
    return;
  }
  box.innerHTML = `<div class="group-head"><h2>모르는 얼굴 <span class="tnum">${n(total)}개</span>${total > list.length ? ` <span class="muted small">중 ${n(list.length)}개 표시</span>` : ''}</h2></div>
    <p class="small muted" style="margin-bottom:12px">같은 사람 얼굴을 눌러 고른 뒤 이름을 붙입니다.</p>
    <div class="fgrid" id="unGrid"></div><div id="nameBar"></div>`;
  const grid = $('unGrid');
  for (const f of list) {
    const cell = faceCell(f.face_id, { state: P.pick.has(f.face_id) ? 'sel' : '' });
    const tile = cell.querySelector('.ftile');
    tile.setAttribute('role', 'checkbox');
    tile.tabIndex = 0;
    tile.setAttribute('aria-checked', String(P.pick.has(f.face_id)));
    const toggle = () => {
      if (P.pick.has(f.face_id)) P.pick.delete(f.face_id); else P.pick.add(f.face_id);
      cell.classList.toggle('sel', P.pick.has(f.face_id));
      tile.setAttribute('aria-checked', String(P.pick.has(f.face_id)));
      $('nameBar').refreshCount?.();
    };
    tile.addEventListener('click', toggle);
    tile.addEventListener('keydown', (e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); toggle(); } });
    grid.append(cell);
  }
  nameBar($('nameBar'), () => [...P.pick], afterNamed);
}

// ---------- xmp 기록 ----------
function xmpDialog() {
  let d = $('xmpDlg');
  if (d) return d;
  d = document.createElement('dialog');
  d.className = 'confirm';
  d.id = 'xmpDlg';
  d.setAttribute('aria-labelledby', 'xmpTitle');
  d.innerHTML = `<h2 id="xmpTitle"></h2><div id="xmpBody"></div>
    <p class="err" id="xmpErr" role="alert" hidden></p>
    <div class="actions" id="xmpActions"></div>`;
  document.body.append(d);
  return d;
}

async function openXmpDialog() {
  let pv;
  try { pv = await api('/api/xmp/preview'); } catch (e) { return showError(e); }
  P.preview = pv;
  paintXmpSlot(true);
  const skipped = pv.skipped || [];
  if (!pv.photos) {
    if (skipped.length) showError(new Error(`${n(skipped.length)}장 건너뜀: ${skipped[0].reason}`));
    return;
  }
  const d = xmpDialog();
  $('xmpTitle').textContent = `사진 ${n(pv.photos)}장의 xmp 에 이름을 기록합니다`;
  $('xmpBody').innerHTML = `<dl class="kv">${(pv.persons || []).map((p) => `<dt>${esc(p.name)}</dt><dd>${n(p.photos)}장</dd>`).join('')}</dl>
    <p class="small muted" style="margin-top:16px">제안 확인 <span class="tnum">${n(pv.suggest_confirmed)}</span> · 묶음 이름 <span class="tnum">${n(pv.cluster_named)}</span></p>
    <p class="small muted">이름만 추가합니다. 기록 탭에서 이 묶음을 되돌릴 수 있습니다.</p>
    ${skipped.length ? `<p class="small">${n(skipped.length)}장 건너뜀: ${esc(skipped[0].reason)}</p>` : ''}`;
  $('xmpErr').hidden = true;
  $('xmpActions').innerHTML = `<button type="button" class="btn" id="xmpCancel">취소</button>
    <button type="button" class="btn primary" id="xmpOk">${n(pv.photos)}장에 기록</button>`;
  $('xmpCancel').addEventListener('click', () => d.close());
  $('xmpOk').addEventListener('click', writeXmp);
  d.showModal();
  $('xmpCancel').focus();
}

async function writeXmp() {
  const ok = $('xmpOk');
  ok.disabled = true;
  P.busy = true;
  let r;
  try {
    r = await api('/api/xmp/write', {});
  } catch (e) {
    P.busy = false;
    $('xmpErr').hidden = false;
    $('xmpErr').textContent = e.message;
    ok.disabled = false;
    return;
  }
  P.busy = false;
  refreshXmpSlot();
  const conflicts = r.conflicts || [];
  const errors = r.errors || [];
  $('xmpTitle').textContent = `${n(r.written)}장에 기록했습니다`;
  $('xmpBody').innerHTML = `<dl class="kv">
      <dt>기록한 사진</dt><dd>${n(r.written)}장</dd>
      <dt>새로 만든 사이드카</dt><dd>${n(r.created || 0)}개</dd>
      <dt>충돌</dt><dd>${n(conflicts.length)}${conflicts.length ? ' (xmp 에 이미 다른 이름이 있어 쓰지 않음)' : ''}</dd>
      ${errors.length ? `<dt>실패</dt><dd>${n(errors.length)}장</dd>` : ''}
      ${(r.skipped || []).length ? `<dt>건너뜀</dt><dd>${n(r.skipped.length)}장 (${esc(r.skipped[0].reason)})</dd>` : ''}
    </dl>`;
  $('xmpActions').innerHTML = `<a class="btn" href="#/history" id="xmpHist">기록 탭에서 되돌리기</a>
    <button type="button" class="btn primary" id="xmpClose">닫기</button>`;
  $('xmpHist').addEventListener('click', () => $('xmpDlg').close());
  $('xmpClose').addEventListener('click', () => { $('xmpDlg').close(); renderPeople(); });
  $('xmpClose').focus();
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
        ${moves.map((m) => `<tr><td class="tnum"><button type="button" class="disclose" aria-expanded="false" data-batch="${esc(m.batch)}">${when(m.at)}</button></td><td class="r">${n(m.count)}장</td><td class="r">${gb(m.bytes || 0)}</td>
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
  $('histBody').querySelectorAll('.disclose').forEach((b) => b.addEventListener('click', () => toggleBatch(b)));
  paintJobLocks();
  $('histBody').querySelectorAll('[data-undo]').forEach((b) => b.addEventListener('click', () => { b.disabled = true; undoMove(b.dataset.undo, false); }));
  $('histBody').querySelectorAll('[data-xundo]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try { await api('/api/xmp/undo', { batch: b.dataset.xundo }); renderHistory(); } catch (e) { showError(e); b.disabled = false; }
  }));
}

// 이동 묶음 펼치기: 어떤 사진이 들어 있는지(F6 H3)
async function toggleBatch(b) {
  const tr = b.closest('tr');
  const open = b.getAttribute('aria-expanded') === 'true';
  if (open) {
    b.setAttribute('aria-expanded', 'false');
    if (tr.nextElementSibling?.classList.contains('batch-files')) tr.nextElementSibling.remove();
    return;
  }
  b.setAttribute('aria-expanded', 'true');
  const row = document.createElement('tr');
  row.className = 'batch-files';
  row.innerHTML = '<td colspan="5"><p class="loading small">목록을 읽는 중</p></td>';
  tr.after(row);
  try {
    const d = await api(`/api/history/move/${encodeURIComponent(b.dataset.batch)}`);
    row.firstElementChild.innerHTML = `<ul class="files">${d.items.map((x) => `<li>${esc(x.rel)}${x.files > 1 ? ` <span class="muted tnum">+${n(x.files - 1)}개</span>` : ''}</li>`).join('')}</ul>`;
  } catch (e) {
    row.firstElementChild.innerHTML = `<p class="err">${esc(e.message)}</p>`;
  }
}

// ---------- 시작 ----------
if (!location.hash) history.replaceState(null, '', '#/start');
onRoute();
pollState();
setInterval(pollState, 1000);
