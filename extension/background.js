// Media Vault — background service worker.
// All network calls live here: an extension service worker with host permissions is not
// subject to the page's CORS or mixed-content rules, so calling http://127.0.0.1 from a
// https://www.youtube.com tab works without weakening the server.
import { MV_BASE as DEFAULT_BASE, MV_TOKEN as DEFAULT_TOKEN } from './config.js';

async function config() {
  const stored = await chrome.storage.sync.get({ base: DEFAULT_BASE, token: DEFAULT_TOKEN });
  return {
    base: String(stored.base || DEFAULT_BASE).replace(/\/+$/, ''),
    token: String(stored.token || DEFAULT_TOKEN || ''),
  };
}

async function api(path, method = 'GET', body = null) {
  const { base, token } = await config();
  const res = await fetch(base + path, {
    method,
    headers: {
      ...(body ? { 'content-type': 'application/json' } : {}),
      ...(token ? { authorization: `Bearer ${token}` } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = { detail: text.slice(0, 200) };
  }
  if (!res.ok) {
    const err = new Error(data.detail || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case 'ping':
          sendResponse({ ok: true, data: await api('/api/health') });
          break;
        case 'state':
          sendResponse({ ok: true, data: await api('/api/state') });
          break;
        case 'openUrl': {
          const { base, token } = await config();
          sendResponse({ ok: true, url: token ? `${base}/?token=${encodeURIComponent(token)}` : base });
          break;
        }
        case 'queue':
          sendResponse({
            ok: true,
            data: await api('/api/jobs', 'POST', {
              url: msg.url,
              kind: msg.kind,
              quality: msg.quality,
              ...(msg.audio_format ? { audio_format: msg.audio_format } : {}),
            }),
          });
          break;
        case 'subscriptions':
          sendResponse({ ok: true, data: await api('/api/subscriptions') });
          break;
        case 'runSub':
          sendResponse({ ok: true, data: await api(`/api/subscriptions/${msg.id}/run`, 'POST', {}) });
          break;
        case 'subscribe':
          sendResponse({
            ok: true,
            data: await api('/api/subscriptions', 'POST', {
              url: msg.url,
              name: msg.name || '',
              max_new: 10,
              interval_minutes: 360,
              backfill: false,
            }),
          });
          break;
        default:
          sendResponse({ ok: false, error: 'unknown message' });
      }
    } catch (err) {
      sendResponse({ ok: false, error: String(err.message || err), status: err.status || 0 });
    }
  })();
  return true; // keep the channel open for the async reply
});

chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());

// ---------------------------------------------------------------- right-click menu
const VIDEO_PATTERNS = ['*://*.youtube.com/watch*', '*://youtu.be/*', '*://*.youtube.com/shorts/*'];

function buildMenus() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: 'mv-link-video',
      title: 'Media Vault: download this video',
      contexts: ['link'],
      targetUrlPatterns: VIDEO_PATTERNS,
    });
    chrome.contextMenus.create({
      id: 'mv-link-audio',
      title: 'Media Vault: download audio (MP3)',
      contexts: ['link'],
      targetUrlPatterns: VIDEO_PATTERNS,
    });
    chrome.contextMenus.create({
      id: 'mv-page-video',
      title: 'Media Vault: download this page',
      contexts: ['page'],
      documentUrlPatterns: VIDEO_PATTERNS,
    });
  });
}

chrome.runtime.onInstalled.addListener(buildMenus);
chrome.runtime.onStartup.addListener(buildMenus);

chrome.contextMenus.onClicked.addListener((info) => {
  const url = info.linkUrl || info.pageUrl;
  if (!url) return;
  const audio = info.menuItemId === 'mv-link-audio';
  api('/api/jobs', 'POST', {
    url,
    kind: audio ? 'audio' : 'video',
    quality: 'best',
    ...(audio ? { audio_format: 'mp3' } : {}),
  }).catch((err) => {
    // No page to toast into (a context menu has no content script guarantee) — log it.
    console.warn('Media Vault:', err.message);
  });
});
