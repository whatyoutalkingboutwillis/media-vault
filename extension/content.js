// Media Vault for YouTube — puts Download / Subscribe buttons on the watch page.
(() => {
  if (window.__mvInjected) return;
  window.__mvInjected = true;

  const FORMATS = [
    { label: 'Best quality video', kind: 'video', quality: 'best' },
    { label: '2160p (4K)', kind: 'video', quality: '2160' },
    { label: '1440p', kind: 'video', quality: '1440' },
    { label: '1080p', kind: 'video', quality: '1080' },
    { label: '720p', kind: 'video', quality: '720' },
    { label: '480p', kind: 'video', quality: '480' },
    { label: 'Audio — MP3', kind: 'audio', quality: 'best', audio_format: 'mp3' },
    { label: 'Audio — M4A', kind: 'audio', quality: 'best', audio_format: 'm4a' },
    { label: 'Audio — FLAC', kind: 'audio', quality: 'best', audio_format: 'flac' },
  ];

  const send = (msg) =>
    new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (res) => resolve(res || { ok: false, error: 'no response' }));
      } catch (err) {
        resolve({ ok: false, error: String(err && err.message ? err.message : err) });
      }
    });

  const videoId = () => {
    const url = new URL(location.href);
    if (url.pathname === '/watch') return url.searchParams.get('v');
    const m = url.pathname.match(/^\/shorts\/([\w-]{11})/);
    return m ? m[1] : null;
  };

  const channelId = () => {
    const meta = document.querySelector('meta[itemprop="channelId"]');
    if (meta && meta.content) return meta.content;
    const link = document.querySelector('ytd-video-owner-renderer a[href^="/channel/"], #owner a[href^="/channel/"]');
    const m = link && link.getAttribute('href').match(/\/channel\/([\w-]+)/);
    return m ? m[1] : null;
  };

  // ------------------------------------------------------------------ toast
  let toastTimer = null;
  function toast(text, kind = 'ok') {
    let el = document.getElementById('mv-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'mv-toast';
      document.documentElement.appendChild(el);
    }
    el.textContent = text;
    el.className = `mv-toast mv-${kind}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el && el.remove(), kind === 'error' ? 6000 : 3500);
  }

  // ------------------------------------------------------------------ actions
  async function queue(format) {
    const id = videoId();
    if (!id) return;
    const res = await send({
      type: 'queue',
      url: `https://www.youtube.com/watch?v=${id}`,
      kind: format.kind,
      quality: format.quality,
      audio_format: format.audio_format,
    });
    if (!res.ok) {
      toast(`Media Vault: ${res.error}`, 'error');
      return;
    }
    const created = (res.data && res.data.created) || [];
    const skipped = (res.data && res.data.skipped) || [];
    if (created.length) toast(`Queued ${format.label} ✓`, 'ok');
    else if (skipped.length) toast(`Already in the vault — ${skipped[0].reason}`, 'warn');
    else toast('Queued ✓', 'ok');
  }

  async function subscribe() {
    const cid = channelId();
    if (!cid) {
      toast('Media Vault: channel not found on this page', 'error');
      return;
    }
    const url = `https://www.youtube.com/channel/${cid}`;
    const existing = await send({ type: 'subscriptions' });
    if (existing.ok) {
      const subs = (existing.data && existing.data.subscriptions) || [];
      const match = subs.find((s) => String(s.url || '').includes(cid));
      if (match) {
        toast(`Already subscribed in Media Vault (${match.name || 'channel'})`, 'warn');
        return;
      }
    }
    const name = (document.querySelector('ytd-channel-name #text a, #owner #channel-name a') || {}).textContent || '';
    const res = await send({ type: 'subscribe', url, name: name.trim() });
    toast(res.ok ? `Subscribed${name ? ` to ${name.trim()}` : ''} ✓` : `Media Vault: ${res.error}`, res.ok ? 'ok' : 'error');
  }

  // ------------------------------------------------------------------ UI
  function build() {
    const wrap = document.createElement('div');
    wrap.id = 'mv-actions';
    wrap.innerHTML = `
      <div class="mv-split">
        <button class="mv-btn mv-main" title="Queue with your Media Vault">
          <span class="mv-dot" id="mv-dot"></span> Download
        </button>
        <button class="mv-btn mv-caret" title="Choose a format" aria-label="Choose a format">▾</button>
      </div>
      <div class="mv-menu" id="mv-menu" hidden>
        ${FORMATS.map(
          (f, i) =>
            `<button class="mv-item" data-i="${i}">
               <span class="mv-item-kind">${f.kind === 'audio' ? '♪' : '▶'}</span>${f.label}
             </button>`
        ).join('')}
        <button class="mv-item mv-open"><span class="mv-item-kind">↗</span>Open Media Vault</button>
      </div>
      <button class="mv-btn mv-sub" title="Follow this channel in Media Vault">Subscribe</button>
    `;

    wrap.querySelector('.mv-main').addEventListener('click', () => queue(FORMATS[0]));
    wrap.querySelector('.mv-caret').addEventListener('click', (e) => {
      e.stopPropagation();
      const menu = wrap.querySelector('#mv-menu');
      menu.hidden = !menu.hidden;
    });
    wrap.querySelectorAll('.mv-item[data-i]').forEach((btn) => {
      btn.addEventListener('click', () => {
        wrap.querySelector('#mv-menu').hidden = true;
        queue(FORMATS[Number(btn.dataset.i)]);
      });
    });
    wrap.querySelector('.mv-open').addEventListener('click', async () => {
      const res = await send({ type: 'openUrl' });
      if (res.ok && res.url) window.open(res.url, '_blank', 'noopener');
      else toast(`Media Vault: ${res.error || 'unknown error'}`, 'error');
    });
    wrap.querySelector('.mv-sub').addEventListener('click', subscribe);

    document.addEventListener('click', (e) => {
      if (!wrap.contains(e.target)) {
        const menu = wrap.querySelector('#mv-menu');
        if (menu) menu.hidden = true;
      }
    });

    return wrap;
  }

  function markConnection(wrap) {
    send({ type: 'ping' }).then((res) => {
      const dot = wrap.querySelector('#mv-dot');
      if (!dot) return;
      dot.className = `mv-dot ${res.ok ? 'mv-ok' : 'mv-bad'}`;
      dot.title = res.ok ? 'Media Vault reachable' : `Media Vault unreachable: ${res.error}`;
      if (!res.ok) toast(`Media Vault unreachable — is the service running? (${res.error})`, 'error');
    });
  }

  function placeWatchPage() {
    if (document.getElementById('mv-actions')) return;
    const anchors = [
      '#top-level-buttons-computed',
      'ytd-watch-metadata #top-level-buttons-computed',
      '#actions-inner #top-level-buttons-computed',
      '#above-the-fold #title',
    ];
    const anchor = anchors.map((s) => document.querySelector(s)).find(Boolean);
    const wrap = build();
    if (anchor) {
      anchor.appendChild(wrap);
    } else {
      wrap.classList.add('mv-floating');
      document.documentElement.appendChild(wrap);
    }
    markConnection(wrap);
  }

  function placeShorts() {
    if (document.getElementById('mv-actions')) return;
    const wrap = build();
    wrap.classList.add('mv-floating', 'mv-shorts');
    document.documentElement.appendChild(wrap);
    markConnection(wrap);
  }

  let lastKey = '';

  function ensure() {
    const path = location.pathname;
    const id = videoId();
    const key = `${path}|${id || ''}`;
    const existing = document.getElementById('mv-actions');

    // Same video and our button is still attached → nothing to do. YouTube mutates the DOM
    // constantly (progress bar, comments); rebuilding on every tick would flicker the menu.
    if (existing && existing.isConnected && key === lastKey) return;
    if (existing) existing.remove();
    lastKey = key;

    if (path === '/watch' && id) placeWatchPage();
    else if (path.startsWith('/shorts/') && id) placeShorts();
  }

  let pending = null;
  let lastRun = 0;
  function schedule() {
    if (pending) return; // coalesce bursts of mutations
    const wait = Math.max(0, 800 - (Date.now() - lastRun));
    pending = setTimeout(() => {
      pending = null;
      lastRun = Date.now();
      ensure();
    }, wait);
  }

  document.addEventListener('yt-navigate-finish', schedule);
  new MutationObserver(schedule).observe(document.documentElement, { childList: true, subtree: true });
  ensure();
})();
