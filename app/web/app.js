'use strict';

// Thumbnails are remote and can 404; CSP forbids inline handlers, so hide them centrally.
document.addEventListener('error', (event) => {
  const el = event.target;
  if (el && el.tagName === 'IMG' && el.hasAttribute('data-hide-on-error')) {
    el.style.display = 'none';
  }
}, true);

// --------------------------------------------------------------- helpers
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const fmtBytes = (n) => {
  if (!n || n < 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
};
const fmtSpeed = (n) => (!n ? '' : `${fmtBytes(n)}/s`);
const fmtEta = (s) => {
  if (s === null || s === undefined || s < 0) return '';
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return m > 59 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}:${String(sec).padStart(2, '0')}`;
};
const fmtDuration = (s) => {
  if (!s) return '';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = Math.floor(s % 60);
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}` : `${m}:${String(sec).padStart(2, '0')}`;
};
const ago = (ts) => {
  if (!ts) return '';
  const d = Date.now() / 1000 - ts;
  if (d < 60) return 'just now';
  if (d < 3600) return `${Math.floor(d / 60)}m ago`;
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
  return `${Math.floor(d / 86400)}d ago`;
};
const until = (ts) => {
  if (!ts) return '—';
  const d = ts - Date.now() / 1000;
  if (d <= 0) return 'due now';
  if (d < 3600) return `in ${Math.round(d / 60)}m`;
  if (d < 86400) return `in ${Math.round(d / 3600)}h`;
  return `in ${Math.round(d / 86400)}d`;
};

function toast(message, kind = 'info', ms = 4200) {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = message;
  $('#toasts').appendChild(el);
  setTimeout(() => el.remove(), ms);
}

async function api(path, method = 'GET', body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && (data.detail || data.message)) || `HTTP ${res.status}`);
  return data;
}

// --------------------------------------------------------------- app state
let STATE = null;
let activeTab = 'queue';
let settingsDirty = false;
let lastJobRender = '';
let lastLibRender = '';
let lastSubRender = '';
let lastLibCount = -1;
let lastJobCounts = '';

// The library is fetched on its own paged endpoint: /api/state is polled every second and
// must not carry hundreds of rows.
const LIB = { items: [], total: 0, limit: 60, query: '', kind: '', sort: 'newest' };
// Same idea for finished jobs — the poll only carries the active queue.
const JOBS = { items: [], total: 0, limit: 60 };

const BOOL_KEYS = ['remote_components', 'impersonate_fallback', 'embed_thumbnail', 'embed_metadata', 'sponsorblock', 'playlist', 'restrict_filenames', 'archive', 'verbose_logging', 'notify_on_done', 'subscriptions_enabled'];
const NUM_KEYS = ['max_parallel_jobs', 'fragments', 'sleep_requests', 'max_attempts', 'playlist_limit'];
const STR_KEYS = ['download_dir', 'output_template', 'video_quality', 'audio_format', 'audio_quality', 'ratelimit', 'cookie_mode',
  'cookie_browser', 'cookie_profile', 'cookie_file', 'impersonate', 'js_runtime', 'client_ladder', 'proxy', 'engine_channel'];
const ALL_KEYS = [...BOOL_KEYS, ...NUM_KEYS, ...STR_KEYS];

// --------------------------------------------------------------- rendering
function renderHeader() {
  const h = STATE.health || {};
  $('#app-version').textContent = `v${STATE.version}`;
  const engineChip = $('#chip-engine');
  engineChip.innerHTML = `engine <b>${esc(h.engine)}</b>`;
  engineChip.className = 'chip ' + (h.stale ? 'warn' : 'good');
  engineChip.title = h.stale ? `Upstream is ${h.latest} — update before debugging` : 'Engine is current';

  $('#chip-stack').innerHTML =
    `ffmpeg <b>${esc(h.ffmpeg || 'missing')}</b> · js <b>${esc(h.js_runtime || 'none')}</b>`;
  $('#chip-stack').className = 'chip ' + (h.ffmpeg ? '' : 'bad');

  const free = h.disk_free;
  const diskChip = $('#chip-disk');
  if (free === null || free === undefined) {
    diskChip.textContent = 'disk ?';
    diskChip.className = 'chip';
  } else {
    diskChip.innerHTML = `disk <b>${fmtBytes(free)}</b> free`;
    diskChip.className = 'chip ' + (h.disk_low ? 'bad' : '');
    diskChip.title = h.disk_low
      ? 'Low on space — downloads will start failing. Free some space or point the download folder elsewhere.'
      : 'Free space where downloads are written';
  }

  const counts = STATE.stats.counts || {};
  const running = (counts.running || 0) + (counts.processing || 0);
  const queued = (counts.queued || 0) + (counts.retry_wait || 0);
  const chip = $('#chip-queue');
  chip.innerHTML = running ? `<span class="dot"></span> ${running} active · ${queued} waiting`
    : queued ? `${queued} waiting` : 'idle';
  chip.className = 'chip ' + (running ? 'good' : '');

  $('#count-queue').textContent = Object.entries(counts)
    .filter(([k]) => !['done', 'cancelled', 'failed', 'skipped'].includes(k))
    .reduce((a, [, v]) => a + v, 0);
  $('#count-library').textContent = STATE.stats.library_count || 0;
  const subs = STATE.subscriptions || [];
  $('#count-subs').textContent = subs.filter((s) => s.enabled).length;
}

function thumbFor(job) {
  if (job.thumbnail) return job.thumbnail;
  if (job.video_id) return `https://i.ytimg.com/vi/${encodeURIComponent(job.video_id)}/mqdefault.jpg`;
  return null;
}

function jobRow(job) {
  const st = job.status;
  const active = st === 'running' || st === 'processing';
  const pct = Math.max(0, Math.min(100, job.progress || 0));
  const thumb = thumbFor(job);
  const title = job.title || job.url;
  const bits = [];
  if (job.uploader) bits.push(esc(job.uploader));
  if (job.duration) bits.push(fmtDuration(job.duration));
  bits.push(`<span class="badge ${esc(st)}">${esc(st.replace('_', ' '))}</span>`);
  if (job.kind === 'audio') bits.push('audio');
  if (st === 'done') {
    if (job.filesize) bits.push(fmtBytes(job.filesize));
  } else if (job.total_bytes) {
    bits.push(`${fmtBytes(job.downloaded_bytes)} / ${fmtBytes(job.total_bytes)}`);
  }
  if (active && job.speed) bits.push(fmtSpeed(job.speed));
  if (active && job.eta) bits.push(`ETA ${fmtEta(job.eta)}`);
  if (job.attempts > 1) bits.push(`attempt ${job.attempts}/${job.max_attempts}`);
  if (job.client_used) bits.push(esc(job.client_used));
  if (job.subscription_id) {
    const sub = (STATE.subscriptions || []).find((s) => s.id === job.subscription_id);
    bits.push(`↻ ${esc(sub ? sub.name : 'subscription ' + job.subscription_id)}`);
  }
  if (job.error_class) bits.push(`<span class="err">${esc(job.error_class)}</span>`);
  if (job.error_message && !active) {
    bits.push(`<span class="err" title="${esc(job.error_message)}">${esc(job.error_message.slice(0, 110))}${job.error_message.length > 110 ? '…' : ''}</span>`);
  }

  const buttons = [];
  if (active || st === 'queued' || st === 'retry_wait') {
    buttons.push(`<button class="btn small danger" data-action="cancel" data-id="${job.id}">Cancel</button>`);
  }
  if (['failed', 'needs_auth', 'cancelled'].includes(st)) {
    buttons.push(`<button class="btn small" data-action="retry" data-id="${job.id}">Retry</button>`);
  }
  if (st === 'done' && job.output_path) {
    const key = job.video_id ? `${job.video_id}:${job.kind}` : '';
    buttons.push(`<button class="btn small" data-action="play" data-id="${job.id}">Play</button>`);
    if (key) {
      buttons.push(`<button class="btn small" data-action="preview" data-key="${esc(key)}" data-kind="${esc(job.kind)}" data-title="${esc(job.title || '')}" data-job="${job.id}">Preview</button>`);
    }
    buttons.push(`<button class="btn small" data-action="open" data-id="${job.id}">Folder</button>`);
  }
  buttons.push(`<button class="btn small" data-action="log" data-id="${job.id}" title="Job log">Log</button>`);
  if (!active) buttons.push(`<button class="btn small" data-action="delete" data-id="${job.id}" title="Remove from queue">×</button>`);

  const showBar = active || st === 'queued' || st === 'retry_wait';
  const barCls = st === 'processing' || (st === 'running' && !pct) ? 'progress indeterminate' : 'progress';
  const bar = showBar ? `<div class="${barCls}"><i style="width:${st === 'processing' ? 100 : pct}%"></i></div>` : '';

  return `<div class="job ${active ? 'running' : ''} ${job.error_class ? 'error' : ''}">
    ${thumb
      ? `<img class="thumb" src="${esc(thumb)}" alt="" loading="lazy" data-hide-on-error />`
      : `<div class="thumb placeholder">${job.kind === 'audio' ? '♪' : '▶'}</div>`}
    <div>
      <div class="title">${esc(title)}</div>
      <div class="meta">${bits.join(' · ')}</div>
      ${bar}
      ${job.error_hint && !active ? `<div class="meta" style="margin-top:6px"><span class="err">${esc(job.error_hint)}</span></div>` : ''}
    </div>
    <div class="actions">${buttons.join('')}</div>
  </div>`;
}

function renderQueue() {
  const list = $('#queue-list');
  const active = STATE.jobs || [];
  const finished = JOBS.items || [];

  const signature = JSON.stringify([
    active.map((j) => [
      j.id, j.status, Math.round(j.progress || 0), j.attempts, j.error_class, j.error_message, j.error_hint,
      j.title, j.speed ? Math.round(j.speed) : 0, j.eta, j.downloaded_bytes, j.output_path, j.client_used,
    ]),
    finished.map((j) => [j.id, j.status]),
    JOBS.total,
  ]);
  if (signature === lastJobRender) return;
  lastJobRender = signature;

  const counts = STATE.stats.counts || {};
  const failed = (counts.failed || 0) + (counts.needs_auth || 0);
  const finishedTotal = (counts.done || 0) + (counts.cancelled || 0) + (counts.skipped || 0);
  $('#queue-summary').textContent =
    `${active.length} active · ${failed} need attention · ${finished.length} of ${finishedTotal} finished shown`;
  $('#btn-retry-failed').disabled = failed === 0;
  $('#btn-clear-finished').disabled = finishedTotal === 0;
  const more = $('#btn-jobs-more');
  if (more) more.style.display = finished.length < JOBS.total ? '' : 'none';

  const rows = [...active, ...finished];
  if (!rows.length) {
    list.innerHTML = '<div class="empty">Queue is empty — paste a link above.</div>';
    return;
  }
  list.innerHTML = rows.map(jobRow).join('');
}

async function loadJobs({ append = false } = {}) {
  try {
    const offset = append ? (JOBS.items || []).length : 0;
    const res = await api(`/api/jobs?status=finished&limit=${JOBS.limit}&offset=${offset}`);
    JOBS.items = append ? [...(JOBS.items || []), ...res.jobs] : res.jobs;
    JOBS.total = res.total;
    renderQueue();
  } catch (err) {
    toast(`Queue: ${err.message}`, 'error');
  }
}

function itemCard(it) {
  const thumb = it.thumbnail || (it.video_id ? `https://i.ytimg.com/vi/${encodeURIComponent(it.video_id)}/mqdefault.jpg` : '');
  const mp3 = it.kind === 'video' && it.video_id
    ? `<button class="btn small" data-action="mp3-item" data-vid="${esc(it.video_id)}" title="Queue just the audio (MP3)">MP3</button>`
    : '';
  return `<div class="card">
    ${thumb ? `<img src="${esc(thumb)}" alt="" loading="lazy" data-hide-on-error />` : ''}
    <div class="body">
      <div class="name">${esc(it.title || it.video_id)}</div>
      <div class="sub">${esc(it.uploader || '')}${it.duration ? ` · ${fmtDuration(it.duration)}` : ''}</div>
      <div class="sub">${esc((it.ext || '').toUpperCase())} · ${fmtBytes(it.filesize)} · ${ago(it.added_at)}</div>
    </div>
    <div class="row">
      <button class="btn small" data-action="play-item" data-id="${esc(it.item_key)}">Play</button>
      <button class="btn small" data-action="preview-item" data-key="${esc(it.item_key)}" data-kind="${esc(it.kind)}" data-title="${esc(it.title || '')}" data-ext="${esc(it.ext || '')}">Preview</button>
      ${mp3}
      <button class="btn small" data-action="open-item" data-id="${esc(it.item_key)}">Folder</button>
      <button class="btn small danger" data-action="forget-item" data-id="${esc(it.item_key)}" data-path="${esc(it.path)}" title="Remove from library (file stays on disk)">×</button>
    </div>
  </div>`;
}

function renderLibrary() {
  const grid = $('#library-grid');
  const items = LIB.items || [];
  const bytes = (STATE && STATE.stats && STATE.stats.library_bytes) || 0;
  const filtered = Boolean(LIB.query || LIB.kind);
  $('#library-summary').textContent = LIB.total
    ? `${items.length} of ${LIB.total} shown · ${fmtBytes(bytes)}`
    : filtered ? 'Nothing matches those filters.' : 'Library is empty.';

  const more = $('#btn-library-more');
  if (more) more.style.display = items.length < LIB.total ? '' : 'none';

  const signature = JSON.stringify([LIB.query, LIB.kind, LIB.sort,
    items.map((i) => [i.item_key, i.filesize, i.path, i.title])]);
  if (signature === lastLibRender) return;
  lastLibRender = signature;

  if (!items.length) {
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1">${filtered ? 'Nothing matches those filters.' : 'Nothing downloaded yet.'}</div>`;
    return;
  }
  grid.innerHTML = items.map(itemCard).join('');
}

async function loadLibrary({ append = false } = {}) {
  try {
    const offset = append ? (LIB.items || []).length : 0;
    const params = new URLSearchParams({
      q: LIB.query, kind: LIB.kind, sort: LIB.sort,
      limit: String(LIB.limit), offset: String(offset),
    });
    const res = await api(`/api/library?${params}`);
    LIB.items = append ? [...(LIB.items || []), ...res.items] : res.items;
    LIB.total = res.total;
    renderLibrary();
  } catch (err) {
    toast(`Library: ${err.message}`, 'error');
  }
}

function fillSettings() {
  if (settingsDirty) return;
  const s = STATE.settings;
  for (const key of ALL_KEYS) {
    const el = document.getElementById('s-' + key);
    if (!el) continue;
    if (el.type === 'checkbox') el.checked = !!s[key];
    else {
      el.value = s[key] ?? '';
      // a stored value outside the option list would otherwise render blank
      if (el.tagName === 'SELECT' && el.value !== String(s[key] ?? '')) {
        const opt = document.createElement('option');
        opt.value = String(s[key]);
        opt.textContent = String(s[key]);
        el.appendChild(opt);
        el.value = String(s[key]);
      }
    }
  }
  syncCookieFields();
}

function syncCookieFields() {
  const mode = $('#s-cookie_mode').value;
  $('#wrap-cookie_browser').style.display = mode === 'browser' ? '' : 'none';
  $('#wrap-cookie_profile').style.display = mode === 'browser' ? '' : 'none';
  $('#wrap-cookie_file').style.display = mode === 'file' ? '' : 'none';
}

function collectSettings() {
  const out = {};
  for (const key of ALL_KEYS) {
    const el = document.getElementById('s-' + key);
    if (!el) continue;
    if (el.type === 'checkbox') out[key] = el.checked;
    else if (NUM_KEYS.includes(key)) out[key] = Number(el.value) || 0;
    else out[key] = el.value;
  }
  return out;
}

async function renderDiagnostics() {
  const h = STATE.health || {};
  const s = STATE.settings;
  $('#diag-kv').innerHTML = `
    <div>engine</div><div class="mono">${esc(h.engine)} ${h.stale ? `<span class="chip warn">upstream ${esc(h.latest)}</span>` : '<span class="chip good">current</span>'}</div>
    <div>ffmpeg</div><div class="mono">${esc(h.ffmpeg || 'not found')}</div>
    <div>JS runtime</div><div class="mono">${esc(h.js_runtime || 'none — signatures may fail')}</div>
    <div>free disk</div><div class="mono">${h.disk_free ? fmtBytes(h.disk_free) : 'unknown'}</div>
    <div>downloads</div><div class="mono">${esc(s.download_dir)}</div>
    <div>queue</div><div class="mono">${STATE.runner.running} running · ${JSON.stringify(STATE.stats.counts)}</div>
    <div>library</div><div class="mono">${STATE.stats.library_count} items · ${fmtBytes(STATE.stats.library_bytes)}</div>`;

  const upd = STATE.engine_update || {};
  $('#update-status').textContent = upd.running ? (upd.message || 'updating…')
    : upd.message ? `${upd.message} ${upd.detail ? '' : ''}` : '';

  renderRemoteAccess();

  try {
    const events = await api('/api/events?limit=200');
    $('#event-log').innerHTML = events.events.map((e) => `<div class="logline ${esc(e.level)}">
      <span class="t">${new Date(e.ts * 1000).toLocaleTimeString()}</span>
      <span>${esc(e.message)}</span></div>`).join('') || '<span class="small">no activity yet</span>';
  } catch (err) {
    $('#event-log').textContent = `could not load events: ${err.message}`;
  }
}

function subStatusClass(status) {
  return ({ ok: 'done', partial: 'retry_wait', error: 'failed', queued: 'queued', idle: 'done' })[status] || 'queued';
}

function renderSubs() {
  const list = $('#subs-list');
  const subs = STATE.subscriptions || [];
  const signature = JSON.stringify(
    subs.map((s) => [s.id, s.enabled, s.last_status, s.last_message, s.next_run_at, s.active_jobs, s.done_jobs, s.name])
  );
  if (signature === lastSubRender) return;
  lastSubRender = signature;
  if (!subs.length) {
    list.innerHTML = '<div class="empty">No subscriptions yet — add a channel above and it will fetch new uploads on its own.</div>';
    return;
  }
  list.innerHTML = subs.map((sub) => {
    const status = sub.enabled ? (sub.last_status || 'idle') : 'paused';
    const bits = [
      `<span class="badge ${sub.enabled ? subStatusClass(status) : 'cancelled'}">${esc(status)}</span>`,
      `every ${Math.round(sub.interval_minutes / 60)}h`,
      `next ${until(sub.next_run_at)}`,
      `max ${sub.max_new}/run`,
      sub.backfill ? 'backfill' : 'new only',
      sub.kind === 'audio' ? 'audio' : (String(sub.quality) === 'best' ? 'best' : `${esc(sub.quality)}p`),
    ];
    if (sub.active_jobs) bits.push(`<b>${sub.active_jobs} downloading</b>`);
    if (sub.done_jobs) bits.push(`${sub.done_jobs} downloaded`);
    if (sub.last_run_at) bits.push(`last run ${ago(sub.last_run_at)}`);
    if (sub.destination) bits.push(esc(sub.destination));
    const buttons = [
      `<button class="btn small" data-action="sub-run" data-id="${sub.id}">Run now</button>`,
      `<button class="btn small" data-action="sub-toggle" data-id="${sub.id}">${sub.enabled ? 'Pause' : 'Resume'}</button>`,
      `<button class="btn small danger" data-action="sub-delete" data-id="${sub.id}">×</button>`,
    ];
    return `<div class="job ${sub.active_jobs ? 'running' : ''}">
      <div class="thumb placeholder">↻</div>
      <div>
        <div class="title">${esc(sub.name || sub.url)}</div>
        <div class="meta">${bits.join(' · ')}</div>
        <div class="meta" style="margin-top:4px"><span class="mono" style="overflow-wrap:anywhere">${esc(sub.url)}</span></div>
        ${sub.last_message ? `<div class="meta">last: ${esc(sub.last_message)}</div>` : ''}
      </div>
      <div class="actions">${buttons.join('')}</div>
    </div>`;
  }).join('');
}

async function addSub() {
  const payload = {
    url: $('#sub-url').value.trim(),
    name: $('#sub-name').value.trim(),
    kind: $('#sub-kind').value,
    quality: $('#sub-quality').value,
    interval_minutes: Number($('#sub-interval').value) || 360,
    max_new: Number($('#sub-max-new').value) || 10,
    max_duration: (Number($('#sub-max-duration').value) || 0) * 60,
    destination: $('#sub-destination').value.trim(),
    skip_live: $('#sub-skip-live').checked,
    backfill: $('#sub-backfill').checked,
  };
  if (!payload.url) return toast('Paste a channel or playlist URL first', 'error');
  const btn = $('#btn-add-sub');
  btn.disabled = true;
  try {
    const res = await api('/api/subscriptions', 'POST', payload);
    toast(`Subscription #${res.id} added — first check runs shortly`, 'ok');
    $('#sub-url').value = '';
    $('#sub-name').value = '';
    await refresh();
  } catch (err) {
    toast(err.message, 'error', 6000);
  } finally {
    btn.disabled = false;
  }
}

async function subAction(action, id) {
  try {
    if (action === 'sub-run') {
      await api(`/api/subscriptions/${id}/run`, 'POST', {});
      toast('Checking for new uploads…', 'ok');
    } else if (action === 'sub-toggle') {
      const sub = (STATE.subscriptions || []).find((s) => s.id === id);
      await api(`/api/subscriptions/${id}`, 'POST', { enabled: !sub.enabled });
      toast(sub.enabled ? 'Subscription paused' : 'Subscription resumed', 'ok');
    } else if (action === 'sub-delete') {
      if (!confirm('Delete this subscription? Files already downloaded stay on disk.')) return;
      await api(`/api/subscriptions/${id}`, 'DELETE');
      toast('Subscription deleted', 'ok');
    }
    await refresh();
  } catch (err) {
    toast(err.message, 'error', 6000);
  }
}

async function timerAction(kind) {
  try {
    const res = kind === 'install'
      ? await api('/api/subscriptions/timer/install', 'POST', { every: 30 })
      : await api('/api/subscriptions/timer/uninstall', 'POST', {});
    toast(kind === 'install' ? (res.ok ? 'Auto-run timer installed' : 'Timer install failed: ' + (res.detail || '')) : 'Timer removed',
      res.ok === false ? 'error' : 'ok', 7000);
    const st = await api('/api/subscriptions');
    $('#timer-status').textContent = st.timer.installed ? `installed · ${st.timer.enabled || 'not enabled'}` : 'no timer installed';
  } catch (err) {
    toast(err.message, 'error', 6000);
  }
}

async function renderRemoteAccess() {
  const box = $('#access-urls');
  try {
    const access = await api('/api/access');
    if (access.urls && access.urls.length) {
      box.innerHTML = access.urls.map((u) => `<div><a href="${esc(u)}">${esc(u)}</a></div>`).join('');
      $('#access-note').textContent = `bound to ${access.bound_to} · token required and remembered by the device`;
      const btn = $('#btn-copy-access');
      btn.style.display = '';
      btn.onclick = async () => {
        const text = access.urls.join('\n');
        try {
          await navigator.clipboard.writeText(text);
          toast('URL copied', 'ok');
        } catch {
          window.prompt('Copy this URL:', text);
        }
      };
    } else {
      box.innerHTML = 'Bound to loopback only — reachable from this machine.'
        + '<br><span class="small">For phone access run <code>./run.sh --host 0.0.0.0</code>; '
        + 'a token is generated automatically and shown here.</span>';
      $('#btn-copy-access').style.display = 'none';
      $('#access-note').textContent = '';
    }
  } catch {
    box.textContent = 'unavailable';
  }
}

function render() {
  renderHeader();
  renderQueue();
  renderLibrary();
  renderSubs();
  fillSettings();
  if (activeTab === 'diagnostics') renderDiagnostics();
}

// --------------------------------------------------------------- polling
async function refresh() {
  try {
    const res = await fetch('/api/state');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    STATE = await res.json();
    render();
    const count = (STATE.stats && STATE.stats.library_count) || 0;
    if (count !== lastLibCount) {   // a download finished, was adopted, or was forgotten
      lastLibCount = count;
      loadLibrary();
    }
    const jobCounts = JSON.stringify((STATE.stats && STATE.stats.counts) || {});
    if (jobCounts !== lastJobCounts) {   // a job started, finished or failed
      lastJobCounts = jobCounts;
      loadJobs();
    }
  } catch (err) {
    $('#chip-queue').textContent = 'server unreachable';
    $('#chip-queue').className = 'chip bad';
  }
}

// --------------------------------------------------------------- actions
async function addJobs() {
  const url = $('#urls').value.trim();
  if (!url) return toast('Paste at least one URL first', 'error');
  const kind = $('#kind-toggle button.active').dataset.kind;
  const payload = {
    url,
    kind,
    quality: kind === 'audio' ? 'best' : $('#quality').value,
    playlist: $('#playlist').checked,
  };
  if (kind === 'audio') payload.format_override = $('#audio-format').value;
  const btn = $('#btn-add');
  btn.disabled = true;
  btn.textContent = 'Adding…';
  try {
    const res = await api('/api/jobs', 'POST', payload);
    if (res.created.length) {
      $('#urls').value = '';
      toast(`${res.created.length} job${res.created.length > 1 ? 's' : ''} queued`, 'ok');
      switchTab('queue');
    }
    if (res.skipped && res.skipped.length) {
      toast(`${res.skipped.length} already in the queue — skipped`, 'info', 5000);
    }
    for (const err of res.errors || []) toast(`Could not expand ${err.url}: ${err.error}`, 'error', 7000);
    await refresh();
  } catch (err) {
    toast(err.message, 'error', 6000);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Add to queue';
  }
}

async function inspect() {
  const url = $('#urls').value.trim();
  if (!url) return toast('Paste a URL to inspect', 'error');
  openDialog('Inspecting…', '<p class="small">asking the engine for metadata (no download)</p>');
  try {
    const res = await api('/api/probe', 'POST', { url });
    const rows = res.results.map((r) => {
      if (!r.ok) {
        return `<div class="job error"><div><div class="title">${esc(r.url)}</div>
          <div class="meta"><span class="err">${esc(r.error_class)}</span> ${esc(r.error)}</div>
          <div class="meta" style="margin-top:6px">${esc(r.hint)}</div></div></div>`;
      }
      const d = r.data;
      if (d.type === 'playlist') {
        return `<div class="job"><div><div class="title">${esc(d.title)}</div>
          <div class="meta">playlist · ${d.count} entries</div></div></div>`;
      }
      const heights = (d.available_heights || []).map((h) => `${h}p`).join(', ');
      return `<div class="job">
        ${d.thumbnail ? `<img class="thumb" src="${esc(d.thumbnail)}" alt="" />` : ''}
        <div><div class="title">${esc(d.title)}</div>
        <div class="meta">${esc(d.uploader || '')} · ${fmtDuration(d.duration)} · ${esc(d.extractor || '')} · ${d.format_count} formats</div>
        <div class="meta">heights: ${esc(heights || 'n/a')}</div></div></div>`;
    }).join('');
    openDialog('Inspect result', rows || '<p class="small">no results</p>');
  } catch (err) {
    openDialog('Inspect failed', `<p class="small">${esc(err.message)}</p>`);
  }
}

function openDialog(title, html) {
  $('#dialog-title').textContent = title;
  $('#dialog-body').innerHTML = html;
  $('#dialog').showModal();
}

async function showJobLog(id) {
  openDialog('Job log', '<p class="small">loading…</p>');
  try {
    const res = await api(`/api/jobs/${id}/log?limit=200`);
    const job = res.job;
    const head = `<div class="kv">
      <div>title</div><div>${esc(job.title || '(pending)')}</div>
      <div>status</div><div>${esc(job.status)} · attempt ${job.attempts}/${job.max_attempts}</div>
      <div>url</div><div class="mono" style="overflow-wrap:anywhere">${esc(job.url)}</div>
      ${job.client_used ? `<div>client</div><div class="mono">${esc(job.client_used)}</div>` : ''}
      ${job.output_path ? `<div>file</div><div class="mono" style="overflow-wrap:anywhere">${esc(job.output_path)}</div>` : ''}
      ${job.error_class ? `<div>error</div><div>${esc(job.error_class)} — ${esc(job.error_hint || '')}</div>` : ''}
    </div><div style="height:12px"></div>`;
    const events = res.events.map((e) => `<div class="logline ${esc(e.level)}">
      <span class="t">${new Date(e.ts * 1000).toLocaleTimeString()}</span>
      <span>${esc(e.message)}</span></div>`).join('');
    openDialog('Job log', head + `<div class="logbox">${events || '<span class="small">no log lines</span>'}</div>`);
  } catch (err) {
    openDialog('Job log', `<p class="small">${esc(err.message)}</p>`);
  }
}

let playerContext = null;

function openPreview(key, kind, title, jobId, ext) {
  if (!key) return toast('No library file for this job', 'error');
  playerContext = { key, kind: kind || 'video', jobId: jobId || null };
  const video = $('#player-video');
  const audio = $('#player-audio');
  const src = `/api/media/${encodeURIComponent(key)}`;

  video.pause();
  audio.pause();
  video.removeAttribute('src');
  audio.removeAttribute('src');
  video.style.display = 'none';
  audio.style.display = 'none';
  video.onerror = () => {
    $('#player-note').textContent = 'This browser cannot decode this file — use “Open in system player”.';
    video.style.display = 'none';
  };

  $('#player-title').textContent = title || 'Preview';
  $('#player-note').textContent = 'streaming from your library';

  // Browsers cannot demux Matroska/AVI — trying just yields a black box stuck at 0:00.
  const mediaExt = String(ext || '').toLowerCase();
  const browserCannotPlay = ['mkv', 'avi', 'mov', 'flv', 'wmv'].includes(mediaExt);
  if (kind === 'audio') {
    audio.src = src;
    audio.style.display = '';
    audio.play().catch(() => {});
  } else if (browserCannotPlay) {
    $('#player-note').textContent =
      `${mediaExt.toUpperCase()} does not play in browsers — use “Open in system player”.`;
  } else {
    video.src = src;
    video.style.display = '';
    video.play().catch(() => {});
  }

  const dialog = $('#player');
  if (dialog.open) dialog.close(); // showModal() throws if it is already open
  dialog.showModal();
}

/** Tear the media down. Bound to the dialog's `close` event, never to the button. */
function resetPlayer() {
  const video = $('#player-video');
  const audio = $('#player-audio');
  video.pause();
  audio.pause();
  video.removeAttribute('src');
  audio.removeAttribute('src');
  video.load?.();
  audio.load?.();
  playerContext = null;
}

function closePlayer() {
  const dialog = $('#player');
  if (dialog.open) dialog.close();
  else resetPlayer();
}

async function openInSystemPlayer() {
  if (!playerContext) return;
  const { key, jobId } = playerContext;
  try {
    if (jobId) await api(`/api/jobs/${jobId}/play`, 'POST', {});
    else await api(`/api/items/${encodeURIComponent(key)}/play`, 'POST', {});
  } catch (err) {
    toast(err.message, 'error', 9000);
  }
}

async function jobAction(action, id) {
  try {
    if (action === 'cancel') await api(`/api/jobs/${id}/cancel`, 'POST', {});
    else if (action === 'retry') await api(`/api/jobs/${id}/retry`, 'POST', {});
    else if (action === 'open') await api(`/api/jobs/${id}/open`, 'POST', {});
    else if (action === 'play') await api(`/api/jobs/${id}/play`, 'POST', {});
    else if (action === 'delete') await api(`/api/jobs/${id}`, 'DELETE');
    else if (action === 'log') return showJobLog(id);
    await refresh();
  } catch (err) {
    toast(err.message, 'error', 6000);
  }
}

async function bulkQueue(action) {
  try {
    const res = action === 'retry'
      ? await api('/api/jobs/retry-failed', 'POST', {})
      : await api('/api/jobs/clear-finished', 'POST', {});
    toast(action === 'retry' ? `Retrying ${res.retried} job(s)` : `Cleared ${res.removed} job(s)`, 'ok');
    await refresh();
  } catch (err) {
    toast(err.message, 'error', 6000);
  }
}

async function saveSettings() {
  try {
    const res = await api('/api/settings', 'POST', collectSettings());
    STATE.settings = res.settings;
    settingsDirty = false;
    $('#settings-status').textContent = 'saved';
    toast('Settings saved', 'ok');
    setTimeout(() => { $('#settings-status').textContent = ''; }, 2500);
  } catch (err) {
    toast(err.message, 'error', 6000);
  }
}

async function updateEngine() {
  const btn = $('#btn-update-engine');
  btn.disabled = true;
  try {
    const res = await api('/api/engine/update', 'POST', { channel: $('#s-engine_channel').value });
    toast(res.started ? 'Engine update started' : res.message, res.started ? 'ok' : 'error');
    $('#update-status').textContent = 'updating engine…';
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    setTimeout(() => { btn.disabled = false; }, 1500);
  }
}

async function restartApp() {
  if (!confirm('Relaunch Media Vault? Running downloads are cancelled.')) return;
  try {
    await api('/api/restart', 'POST', { port: Number(location.port) || 8765 });
    toast('Relaunching…', 'ok');
    const started = Date.now();
    const timer = setInterval(async () => {
      try {
        await fetch('/api/health');
        clearInterval(timer);
        location.reload();
      } catch { /* not back yet */ }
      if (Date.now() - started > 20000) { clearInterval(timer); toast('Did not come back — relaunch from the terminal', 'error', 9000); }
    }, 900);
  } catch (err) {
    toast(err.message, 'error');
  }
}

// --------------------------------------------------------------- wiring
function switchTab(name, updateHash = true) {
  if (!['queue', 'library', 'subscriptions', 'settings', 'diagnostics'].includes(name)) name = 'queue';
  activeTab = name;
  if (updateHash && location.hash !== `#${name}`) history.replaceState(null, '', `#${name}`);
  $$('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach((p) => p.classList.toggle('active', p.id === `panel-${name}`));
  if (name === 'diagnostics') renderDiagnostics();
  if (name === 'subscriptions') loadTimerStatus();
  if (name === 'library') loadLibrary();
  if (name === 'queue') loadJobs();
}

async function loadTimerStatus() {
  try {
    const st = await api('/api/subscriptions');
    $('#timer-status').textContent = st.timer.installed
      ? `installed · ${st.timer.enabled || 'not enabled'}`
      : 'no timer installed';
  } catch { /* ignore */ }
}

document.addEventListener('DOMContentLoaded', () => {
  $$('#tabs button').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));

  $$('#kind-toggle button').forEach((b) => b.addEventListener('click', () => {
    $$('#kind-toggle button').forEach((x) => x.classList.toggle('active', x === b));
    const audio = b.dataset.kind === 'audio';
    $('#quality').style.display = audio ? 'none' : '';
    $('#audio-format').style.display = audio ? '' : 'none';
  }));

  $('#btn-add').addEventListener('click', addJobs);
  $('#btn-inspect').addEventListener('click', inspect);
  $('#btn-retry-failed').addEventListener('click', () => bulkQueue('retry'));
  $('#btn-clear-finished').addEventListener('click', () => bulkQueue('clear'));
  $('#btn-jobs-more').addEventListener('click', () => loadJobs({ append: true }));
  let searchTimer = null;
  $('#library-search').addEventListener('input', (e) => {
    LIB.query = e.target.value.trim();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadLibrary(), 250);   // search runs server-side
  });
  $('#library-kind').addEventListener('change', (e) => { LIB.kind = e.target.value; loadLibrary(); });
  $('#library-sort').addEventListener('change', (e) => { LIB.sort = e.target.value; loadLibrary(); });
  $('#btn-library-more').addEventListener('click', () => loadLibrary({ append: true }));
  $('#s-subscriptions_enabled').addEventListener('change', async (e) => {
    try {
      await api('/api/settings', 'POST', { subscriptions_enabled: e.target.checked });
      toast(e.target.checked ? 'Subscriptions run while the app is open' : 'Automatic checks paused', 'ok');
    } catch (err) {
      e.target.checked = !e.target.checked;
      toast(err.message, 'error');
    }
  });
  $('#urls').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); addJobs(); }
  });

  $('#btn-save-settings').addEventListener('click', saveSettings);
  $('#btn-reload-settings').addEventListener('click', async () => {
    settingsDirty = false;
    await refresh();
    toast('Reloaded from disk', 'ok');
  });
  $('#btn-update-engine').addEventListener('click', updateEngine);
  $('#btn-restart').addEventListener('click', restartApp);
  $('#btn-add-sub').addEventListener('click', addSub);
  $('#btn-timer-install').addEventListener('click', () => timerAction('install'));
  $('#btn-timer-uninstall').addEventListener('click', () => timerAction('uninstall'));
  $('#s-cookie_mode').addEventListener('change', syncCookieFields);

  $('#panel-settings').addEventListener('input', () => { settingsDirty = true; });
  $('#panel-settings').addEventListener('change', () => { settingsDirty = true; });

  $('#dialog-close').addEventListener('click', () => $('#dialog').close());
  $('#btn-player-close').addEventListener('click', closePlayer);
  $('#player').addEventListener('close', resetPlayer);
  $('#player').addEventListener('cancel', () => closePlayer());
  $('#player').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closePlayer(); // click the backdrop to dismiss
  });
  $('#btn-player-external').addEventListener('click', openInSystemPlayer);

  document.body.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-action]');
    if (!btn) return;
    const { action, id } = btn.dataset;
    if (['preview', 'preview-item'].includes(action)) {
      return openPreview(btn.dataset.key, btn.dataset.kind, btn.dataset.title,
        btn.dataset.job ? Number(btn.dataset.job) : null, btn.dataset.ext);
    }
    if (['cancel', 'retry', 'open', 'play', 'delete', 'log'].includes(action)) return jobAction(action, Number(id));
    if (['sub-run', 'sub-toggle', 'sub-delete'].includes(action)) return subAction(action, Number(id));
    if (action === 'open-item') {
      try { await api(`/api/items/${encodeURIComponent(id)}/open`, 'POST', {}); }
      catch (err) { toast(err.message, 'error'); }
    }
    if (action === 'play-item') {
      try { await api(`/api/items/${encodeURIComponent(id)}/play`, 'POST', {}); }
      catch (err) { toast(err.message, 'error'); }
    }
    if (action === 'forget-item') {
      if (!confirm('Remove this entry from the library? The file stays on disk.')) return;
      try { await api(`/api/items/${encodeURIComponent(id)}`, 'DELETE'); await refresh(); toast('Removed', 'ok'); }
      catch (err) { toast(err.message, 'error'); }
    }
    if (action === 'mp3-item') {
      const vid = btn.dataset.vid;
      try {
        const res = await api('/api/jobs', 'POST', {
          url: `https://www.youtube.com/watch?v=${vid}`, kind: 'audio', quality: 'best', audio_format: 'mp3',
        });
        if (res.created && res.created.length) toast('MP3 queued ✓', 'ok');
        else if (res.skipped && res.skipped.length) toast(`Not queued — ${res.skipped[0].reason}`, 'warn');
        else toast('Nothing queued', 'warn');
        await refresh();
      } catch (err) { toast(err.message, 'error'); }
    }
  });

  refresh();
  setInterval(refresh, 1000);
  if (location.hash) switchTab(location.hash.slice(1), false);
});
