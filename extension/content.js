// Media Vault for YouTube — Download / Subscribe controls on YouTube itself.
//   watch pages      → inline buttons next to Like/Share
//   shorts           → floating control
//   search/channel/home → a ⤓ badge on every thumbnail (shift-click = MP3)
//   channel pages    → floating Subscribe / Fetch-new pill
//   anywhere         → right-click a video link (handled in background.js)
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

  // ------------------------------------------------------------------ identity
  const watchUrl = (id) => `https://www.youtube.com/watch?v=${id}`;

  function videoIdFromHref(href) {
    try {
      const url = new URL(href, location.origin);
      if (url.pathname === '/watch') return url.searchParams.get('v');
      const m = url.pathname.match(/^\/shorts\/([\w-]{11})/);
      return m ? m[1] : null;
    } catch {
      return null;
    }
  }

  function videoId() {
    return videoIdFromHref(location.href);
  }

  const isChannelPage = () => /^\/(@|channel\/|c\/|user\/)/.test(location.pathname);

  function channelUrl() {
    const canonical = document.querySelector('link[rel="canonical"]');
    if (canonical && /\/channel\/[\w-]+/.test(canonical.href)) return canonical.href;
    return location.origin + location.pathname.split('?')[0];
  }

  function channelId() {
    const meta = document.querySelector('meta[itemprop="channelId"]');
    if (meta && meta.content) return meta.content;
    const link = document.querySelector('ytd-video-owner-renderer a[href^="/channel/"], #owner a[href^="/channel/"]');
    const fromLink = link && link.getAttribute('href').match(/\/channel\/([\w-]+)/);
    if (fromLink) return fromLink[1];
    const fromCanonical = channelUrl().match(/\/channel\/([\w-]+)/);
    return fromCanonical ? fromCanonical[1] : null;
  }

  function channelName() {
    const el = document.querySelector(
      'ytd-channel-name #text, #channel-name #text, #text.ytd-channel-name, ytd-video-owner-renderer #channel-name a'
    );
    return el ? el.textContent.trim() : '';
  }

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
  async function queue(format, url) {
    const target = url && url.includes('/watch') ? url : videoId() ? watchUrl(videoId()) : null;
    if (!target) {
      toast('Media Vault: no video on this page', 'error');
      return { ok: false, error: 'no video' };
    }
    const res = await send({
      type: 'queue',
      url: target,
      kind: format.kind,
      quality: format.quality,
      audio_format: format.audio_format,
    });
    if (!res.ok) {
      toast(`Media Vault: ${res.error}`, 'error');
      return res;
    }
    const created = (res.data && res.data.created) || [];
    const skipped = (res.data && res.data.skipped) || [];
    if (created.length) toast(`Queued ${format.label} ✓`, 'ok');
    else if (skipped.length) toast(`Already in the vault — ${skipped[0].reason}`, 'warn');
    else toast('Queued ✓', 'ok');
    return res;
  }

  async function subscribe() {
    const cid = channelId();
    if (!cid) {
      toast('Media Vault: channel not found on this page', 'error');
      return null;
    }
    const url = `https://www.youtube.com/channel/${cid}`;
    const existing = await send({ type: 'subscriptions' });
    if (existing.ok) {
      const subs = (existing.data && existing.data.subscriptions) || [];
      const match = subs.find((s) => String(s.url || '').includes(cid));
      if (match) {
        toast(`Already subscribed (${match.name || 'channel'})`, 'warn');
        return match;
      }
    }
    const res = await send({ type: 'subscribe', url, name: channelName() });
    if (!res.ok) {
      toast(`Media Vault: ${res.error}`, 'error');
      return null;
    }
    toast(`Subscribed${channelName() ? ` to ${channelName()}` : ''} ✓`, 'ok');
    return res.data;
  }

  // ------------------------------------------------------------------ UI
  // YouTube enforces Trusted Types (`require-trusted-types-for 'script'`), so assigning a
  // plain string to innerHTML throws. Every node is built with DOM calls instead.
  function h(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else node.setAttribute(key, value);
    }
    for (const child of [].concat(children)) node.append(child);
    return node;
  }

  function build() {
    const dot = h('span', { class: 'mv-dot', id: 'mv-dot' });
    const main = h('button', { class: 'mv-btn mv-main', title: 'Queue with your Media Vault' }, [
      dot,
      ' Download',
    ]);
    const caret = h('button', { class: 'mv-btn mv-caret', title: 'Choose a format' }, ['▾']);
    caret.setAttribute('aria-label', 'Choose a format');

    const menu = h('div', { class: 'mv-menu', id: 'mv-menu' });
    menu.hidden = true;
    FORMATS.forEach((f, i) => {
      const item = h('button', { class: 'mv-item', 'data-i': String(i) }, [
        h('span', { class: 'mv-item-kind', text: f.kind === 'audio' ? '♪' : '▶' }),
        f.label,
      ]);
      item.addEventListener('click', () => {
        menu.hidden = true;
        queue(FORMATS[i]);
      });
      menu.append(item);
    });
    const openBtn = h('button', { class: 'mv-item mv-open' }, [
      h('span', { class: 'mv-item-kind', text: '↗' }),
      'Open Media Vault',
    ]);
    openBtn.addEventListener('click', async () => {
      const res = await send({ type: 'openUrl' });
      if (res.ok && res.url) window.open(res.url, '_blank', 'noopener');
      else toast(`Media Vault: ${res.error || 'unknown error'}`, 'error');
    });
    menu.append(openBtn);

    const subBtn = h('button', { class: 'mv-btn mv-sub', title: 'Follow this channel in Media Vault' }, ['Subscribe']);
    subBtn.addEventListener('click', subscribe);

    const wrap = h('div', { id: 'mv-actions' }, [h('div', { class: 'mv-split' }, [main, caret]), menu, subBtn]);

    main.addEventListener('click', () => queue(FORMATS[0]));
    caret.addEventListener('click', (e) => {
      e.stopPropagation();
      menu.hidden = !menu.hidden;
    });
    document.addEventListener('click', (e) => {
      if (!wrap.contains(e.target)) menu.hidden = true;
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

  // ------------------------------------------------------------------ thumbnail badges
  function badgeFor(id) {
    const btn = document.createElement('button');
    btn.className = 'mv-badge';
    btn.textContent = '⤓';
    btn.title = 'Media Vault — click: download video · shift-click: MP3';
    btn.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      const audio = e.shiftKey;
      btn.textContent = '…';
      btn.classList.add('mv-busy');
      const res = await queue(
        audio ? { label: 'MP3', kind: 'audio', quality: 'best', audio_format: 'mp3' } : FORMATS[0],
        watchUrl(id)
      );
      btn.classList.remove('mv-busy');
      btn.textContent = res && res.ok ? '✓' : '!';
      btn.classList.toggle('mv-done', !!(res && res.ok));
      setTimeout(() => {
        btn.textContent = '⤓';
        btn.classList.remove('mv-done');
      }, 2500);
    });
    return btn;
  }

  function decorateThumbnails() {
    const links = document.querySelectorAll(
      'a#thumbnail[href*="/watch?v="], a#thumbnail[href*="/shorts/"], ytd-reel-item-renderer a[href*="/shorts/"]'
    );
    for (const link of links) {
      const holder = link.closest('ytd-thumbnail') || link.parentElement;
      if (!holder || holder.querySelector(':scope > .mv-badge')) continue;
      const id = videoIdFromHref(link.href);
      if (!id) continue;
      if (getComputedStyle(holder).position === 'static') holder.style.position = 'relative';
      holder.appendChild(badgeFor(id));
    }
  }

  // ------------------------------------------------------------------ channel pill
  async function placeChannelPill() {
    if (document.getElementById('mv-channel')) return;
    const dot = h('span', { class: 'mv-dot', id: 'mv-cdot' });
    const label = h('span', { id: 'mv-ctext', text: 'Media Vault' });
    const btn = h('button', { class: 'mv-btn mv-chip' }, [dot, label]);
    const pill = h('div', { id: 'mv-channel' }, [btn]);
    document.documentElement.appendChild(pill);

    const subs = await send({ type: 'subscriptions' });
    if (!subs.ok) {
      dot.className = 'mv-dot mv-bad';
      label.textContent = 'Media Vault offline';
      btn.title = `Media Vault unreachable: ${subs.error}`;
      return;
    }

    const cid = channelId();
    const match = cid
      ? ((subs.data && subs.data.subscriptions) || []).find((s) => String(s.url || '').includes(cid))
      : null;

    if (match) {
      dot.className = 'mv-dot mv-ok';
      label.textContent = 'Fetch new';
      btn.title = `Subscribed — check ${match.name || 'this channel'} for new videos`;
      btn.addEventListener('click', async () => {
        label.textContent = 'Checking…';
        const res = await send({ type: 'runSub', id: match.id });
        label.textContent = 'Fetch new';
        if (!res.ok) toast(`Media Vault: ${res.error}`, 'error');
        else toast('Checking this channel for new videos…', 'ok');
      });
    } else {
      dot.className = 'mv-dot';
      label.textContent = 'Subscribe';
      btn.title = 'Follow this channel in Media Vault';
      btn.addEventListener('click', async () => {
        label.textContent = 'Subscribing…';
        const created = await subscribe();
        label.textContent = created ? 'Fetch new' : 'Subscribe';
        if (created) dot.className = 'mv-dot mv-ok';
      });
    }
  }

  // ------------------------------------------------------------------ lifecycle
  let lastKey = '';

  function ensure() {
    decorateThumbnails();

    const key = `${location.pathname}|${location.search}|${videoId() || ''}`;
    const existing = document.getElementById('mv-actions');
    // Same page and our node is still attached → leave it alone. YouTube mutates the DOM
    // constantly; rebuilding on every tick would flicker the menu.
    if (existing && existing.isConnected && key === lastKey) return;
    if (existing) existing.remove();
    lastKey = key;

    const pill = document.getElementById('mv-channel');
    if (pill && !isChannelPage()) pill.remove();

    if (location.pathname === '/watch' && videoId()) placeWatchPage();
    else if (location.pathname.startsWith('/shorts/') && videoId()) placeShorts();

    if (isChannelPage()) placeChannelPill().catch(() => {});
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

  document.addEventListener('yt-navigate-finish', () => {
    lastKey = ''; // force a rebuild on navigation
    schedule();
  });
  new MutationObserver(schedule).observe(document.documentElement, { childList: true, subtree: true });
  ensure();
})();
