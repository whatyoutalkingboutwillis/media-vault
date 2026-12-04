import { MV_BASE as DEFAULT_BASE, MV_TOKEN as DEFAULT_TOKEN } from './config.js';

const baseEl = document.getElementById('base');
const tokenEl = document.getElementById('token');
const statusEl = document.getElementById('status');

async function load() {
  const stored = await chrome.storage.sync.get({ base: DEFAULT_BASE, token: DEFAULT_TOKEN });
  baseEl.value = stored.base || DEFAULT_BASE;
  tokenEl.value = stored.token || DEFAULT_TOKEN || '';
}

function say(text, kind) {
  statusEl.textContent = text;
  statusEl.className = kind || '';
}

document.getElementById('save').addEventListener('click', async () => {
  const base = (baseEl.value || DEFAULT_BASE).trim().replace(/\/+$/, '');
  const token = tokenEl.value.trim();
  await chrome.storage.sync.set({ base, token });
  say('Saved ✓', 'ok');
});

document.getElementById('test').addEventListener('click', async () => {
  const base = (baseEl.value || DEFAULT_BASE).trim().replace(/\/+$/, '');
  const token = tokenEl.value.trim();
  say('Checking…');
  try {
    const res = await fetch(`${base}/api/health`, {
      headers: token ? { authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const version = data.version || data.engine || JSON.stringify(data).slice(0, 60);
    say(`Connected ✓ (${version})`, 'ok');
  } catch (err) {
    say(`Failed: ${err.message}`, 'bad');
  }
});

load();
