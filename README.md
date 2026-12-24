# Media Vault

A local YouTube (and 1800+ other sites) **video + audio downloader with a GUI**, built on
yt-dlp's Python API. Queue-based, crash-safe, and deliberately dressed for a hostile network.

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-%E2%9C%93-009688)
![Tests](https://img.shields.io/badge/tests-118%20offline-brightgreen)
![License](https://img.shields.io/badge/license-PolyForm%20Noncommercial-blue)

**v1.2** · FastAPI + vanilla JS · SQLite (WAL) · 118 offline tests · PolyForm Noncommercial

| | | | | |
|---|---|---|---|---|
| ![Queue](docs/gallery/queue.jpg) | ![Library](docs/gallery/library.jpg) | ![Subscriptions](docs/gallery/subscriptions.jpg) | ![Settings](docs/gallery/settings.jpg) | ![Diagnostics](docs/gallery/diagnostics.jpg) |

## Run it

```bash
./run.sh                  # first run creates .venv, installs the engine, opens the GUI
./run.sh --check          # doctor: engine, ffmpeg, JS runtime, deps, data dir, free space
```

Run it as a **systemd user service** so it survives logout and restarts on crash:

```bash
./.venv/bin/python -m app.cli install-service     # enabled + auto-restart, port 8765
systemctl --user status media-vault
./.venv/bin/python -m app.cli remove-service      # undo
```

The installer also drops an autostart helper that imports `DISPLAY`/`WAYLAND_DISPLAY` into the
user manager at login, so **Play** keeps working when the server runs as a service.

The launcher is self-healing: if the virtualenv lost a dependency (or was never created),
it repairs it before starting instead of failing mid-download. Launching it while the app is
already running just opens the existing instance.

Or from the desktop menu: **Media Vault** (installed to `~/.local/share/applications`).

Other entry points:

```bash
./run.sh --version                      # app + engine + ffmpeg versions
./.venv/bin/python -m app.cli download URL --audio      # foreground, no GUI
./.venv/bin/python -m app.cli add URL                   # queue for the GUI runner
./.venv/bin/python -m app.cli list
./.venv/bin/python -m app.cli logs 12
./.venv/bin/python -m app.cli engine --check | --update
./.venv/bin/python -m app.cli serve --host 0.0.0.0      # phone access on your LAN (opt-in)
./.venv/bin/python -m app.cli prune --days 7 --logs 30  # abandoned partials + old log lines
./.venv/bin/python -m app.cli adopt                     # register files on disk missing from the library
./.venv/bin/python -m app.cli extension                 # browser-extension config (token + URL)
```

The server binds **127.0.0.1** by default, so nothing is exposed to the network unless you ask.

## What it does

- **Video**: best-preference streams merged into `mp4`, falling back to `mkv` when the codecs
  can't live in mp4 (av1/vp9 + opus). **No re-encode** — merge/remux only.
- **Audio**: `mp3` (or m4a/opus/wav), extracted with ffmpeg, cover art + tags embedded.
- **Queue**: SQLite (WAL) before a single byte is downloaded; survives crashes and restarts.
- **Library**: every finished file is recorded (`video_id:kind`) with size, format, thumb, path.
- **Library browsing**: server-side search by title, channel or video id; filter by video/audio;
  sort by newest, oldest, largest, title or channel; paged with *Load more* so a 5,000-item
  library stays fast. One click per item to queue **just the MP3**.
- **Browser button**: a Chrome extension puts Download (all formats) and Subscribe on the YouTube
  watch page, a `⤓` badge on every thumbnail in search and channel grids, a Subscribe/Fetch pill
  on channel pages, and a right-click menu on any video link.
- **Housekeeping**: `adopt` re-registers files on disk that the database lost track of, `prune`
  deletes abandoned partials and old log lines, and both run automatically at startup.
- **Inspect**: metadata + available heights for a URL without downloading it.
- **Playlists/channels**: expanded into one job per entry, hard-capped by *Max entries per playlist*.
- **Subscriptions**: a channel/playlist as a *source* with filters, a schedule and dedupe resolved
  from the database (not yt-dlp's archive, which claims videos it never downloaded).
- **Library search**, play/reveal buttons, per-job logs.
- **Play** opens the file in your desktop player; **Preview** streams it in the browser
  (Range requests, so seeking works) — the same thing works from your phone over LAN.
- **Bulk queue actions**: retry everything that failed, clear everything finished.
- **Per-job verbose log** toggle (off by default) for when the engine misbehaves.
- **Optional desktop notifications** when a download finishes or needs attention.
- **Crash recovery**: jobs owned by a dead process are requeued on startup, not left "running".

## Security model (read this before exposing the port)

The server binds **127.0.0.1** by default. If you deliberately bind it wider
(`--host 0.0.0.0`), Media Vault:

- **requires a token**, auto-generated once and stored `0600` in the data dir, printed in the
  launch URL (`?token=…`); the browser keeps it as an HttpOnly, SameSite=Strict cookie.
  API clients can send `Authorization: Bearer <token>`.
- **validates the Host header** — only `localhost`, IP literals, or the host you bound to.
  That blocks DNS-rebinding attacks from a malicious page.
- sends a strict **Content-Security-Policy** (no inline script, no framing, no MIME sniffing),
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
- caps request bodies at 1 MB and refuses per-job download folders outside your home directory.

`--no-auth` exists to disable the token; it is not recommended on anything but loopback.
There is no user account system and no TLS — if you need those, put it behind a reverse proxy.

### Use it from your phone (LAN access, opt-in)

```bash
./run.sh --host 0.0.0.0          # token is generated on first run and reused
./run.sh --host 0.0.0.0 --token my-own-token   # or choose your own
```

The launcher prints the URL with the token. **Diagnostics → Remote access** lists every LAN
address with a copy button — open it once on the phone and the HttpOnly cookie keeps you signed
in. Only enable this on a network you trust: the token is the only thing between a device on
your Wi-Fi and your library.

## Playback

- **Play** asks the desktop to open the file (`xdg-open`, falling back to `gio open`). It only
  works when the server runs inside your graphical session — launched from the menu entry or a
  terminal in your desktop. Started from SSH or a service it returns a clear explanation instead
  of pretending it worked.
- **Preview** plays the file in the browser: `GET /api/media/<item_key>` streams it with
  `Range` support, so seeking works. No transcoding — the browser has to decode the codec
  (H.264/AAC, VP9/Opus, AV1 and MP3 are safe; some exotic codecs are not).
- Both are also available on the job rows in the queue, for finished downloads.

## Subscriptions (auto-download new uploads)

A subscription is `(source URL, filters, format prefs, interval, archive)` — not a cron line with
options baked in.

```bash
./.venv/bin/python -m app.cli subs add "https://www.youtube.com/@channel/videos" \
    --name "Channel" --every 360 --max-new 5 --max-duration 3600
./.venv/bin/python -m app.cli subs list
./.venv/bin/python -m app.cli subs run 1 --wait      # run one now
./.venv/bin/python -m app.cli subs run-due --wait    # what the timer runs
./.venv/bin/python -m app.cli subs timer install --every 30
./.venv/bin/python -m app.cli subs timer status
./.venv/bin/python -m app.cli subs timer uninstall
```

Or do all of it from the **Subscriptions** tab in the GUI.

How "new" is decided — this is the part that matters:

- **A bare channel URL is expanded** to its `/videos` and `/shorts` tabs. The channel home page
  only serves a spotlight (often 1–2 videos) — pointing a subscription at `@handle` is the most
  common reason a channel "looks empty". Tabs that don't exist are skipped, not fatal.
- The source is scanned flat (cheap, one request per tab), up to *scan limit* entries (default 500).
- **Backfill (default on)** walks the whole scanned window and skips what you already have, so
  repeated runs fill an existing catalogue. With *new only*, the walk stops at the frontier
  (first downloaded or in-flight item) and the subscription only ever fetches future uploads.
- An item that was already **tried and failed** is skipped without ending the walk — one broken
  video can't freeze the subscription.
- Only *Max new per run* items are ever enqueued, so a big channel is pulled in bounded batches.
- **Dedupe lives in the database, not in yt-dlp's archive file.** `jobs` + `items` know exactly
  what was downloaded, is in flight, or already failed. (A `--download-archive` was tried and
  removed: when yt-dlp walks a playlist it records ids for entries it never downloaded, which
  silently marks whole catalogues as done.)
- If yt-dlp skips a video it *has* downloaded, the job is marked **skipped**, not failed.
- Runs while the GUI is open (a scheduler thread honours each interval). The **systemd user timer**
  covers the rest — it calls the same headless entry point (`python -m app.subscriptions run-due`),
  so it works with the app closed and survives reboots (`Persistent=true`).
- Two runners can't double-run a subscription: it's claimed atomically in SQLite.

## Not getting blocked — what's actually in the box

No downloader can promise immunity; YouTube changes its defences constantly. What this app does
is layer the defences that work and *fail in a defined way* when one doesn't:

| Layer | What it does | Verified here |
|---|---|---|
| **Current engine** | 2026.10.26 in its own venv, one-click update; the #1 cause of breakage | ✅ was 4 months stale on this box |
| **JS runtime** | `node` solves YouTube's signature / PO-token challenges | ✅ 61 formats vs 53 without it |
| **Client ladder** | `default → web_embedded → mweb → android_vr`, each rung retried on a bot wall/403 | ✅ all four verified working from this IP |
| **TLS impersonation** | `curl_cffi` browser fingerprints as the last rung (works, but ~40 s slower — so not the default) | ✅ 18 targets available |
| **Cookies** | browser profile or exported `cookies.txt` for age-gated / bot-walled videos | configured in Settings, never logged |
| **Backoff** | 429/403/network → exponential backoff + jitter, capped, max attempts | ✅ |
| **Politeness** | 2 parallel jobs, 2 fragments, optional rate limit + inter-request sleep | ✅ defaults, all tunable |

Failure taxonomy (all of it maps to a defined behaviour, not a traceback):

| failure | class | behaviour |
|---|---|---|
| "confirm you're not a bot", sign-in, age gate | `auth` | park as `needs_auth`, tell you to refresh cookies |
| HTTP 403 on a media URL | `forbidden` | retry on the next client rung |
| 429 / throttling | `rate_limited` | back off with jitter |
| geo-block | `geo` | fatal, surfaced clearly, no retry loop |
| removed/private/deleted | `unavailable` | fail after one attempt |
| extractor broke | `engine` | retry once, then tell you to update the engine |
| disk full / permission | `environment` | stop, loud error |

If a video is geo-blocked, age-gated behind payment, or DRM-protected, the app stops and tells
you — it does not try to defeat those. Cookies are for **your own** signed-in session.

### When YouTube bot-walls your IP

`Sign in to confirm you're not a bot` is (usually) an **IP-level** block, not a per-video
problem: every player client can fail at once, and plain `yt-dlp` fails too. The app parks those
jobs as **needs auth** instead of retrying forever. In order of preference:

1. **Cookies from a signed-in browser** — Settings → Cookies → *Read from a browser profile*
   (pick the browser you're logged into YouTube with), then **Retry failed**. Chrome on Linux
   needs `secretstorage` (already in `requirements.txt`).
2. **Slow down** — one job at a time, one fragment, a sleep between requests (Settings →
   Politeness). A big burst is what usually triggers the wall.
3. **Wait it out** — these blocks are often temporary (hours), or change egress (VPN/proxy you
   are entitled to use).

## Browser button (Chrome extension)

`extension/` is a Manifest V3 extension that puts **Download** and **Subscribe** on the YouTube
watch page, so you can queue the video you are already looking at.

```bash
./.venv/bin/python -m app.cli extension     # writes extension/config.js (token, mode 0600)
```

Then in Chrome: `chrome://extensions` → enable **Developer mode** → **Load unpacked** →
select the `extension` folder. Open any YouTube video and the controls appear next to Like/Share
(a floating button is used for Shorts, or if the page layout changes).

- **Download ▾** — best, 4K, 1440p, 1080p, 720p, 480p, or audio as MP3 / M4A / FLAC.
- **Subscribe** — follows the channel in Media Vault (no backfill; existing videos are untouched).
- **Search results, channel grids, home, sidebars** — a `⤓` badge on every thumbnail: click for the
  video, **shift-click** for MP3.
- **Channel pages** — a floating pill that reads *Subscribe*, then *Fetch new* once you follow the
  channel (it triggers a subscription run for that channel only).
- **Anywhere** — right-click a video link → *Media Vault: download this video / audio (MP3)*.
- A dot shows whether the local service is reachable; the toolbar icon opens settings.

The token is required because Media Vault listens on `127.0.0.1`; `extension/config.js` holds it
and is **gitignored**, so a copied repo never carries a credential. All requests go through the
extension's service worker, which is not subject to the page's CORS or mixed-content rules.

## How it's built

```
app/
  engine.py    yt-dlp API wrapper: option building, client ladder, cancel, output resolution
  worker.py    supervisor thread + job threads, retry/backoff, crash recovery, status transitions
  subscriptions.py  sources + filters + schedule + per-source archive + systemd timer
  security.py  Host allowlist, token auth, CSP headers
  classify.py  failure taxonomy (message → class → behaviour)
  db.py        SQLite WAL: jobs, items, events, settings, subscriptions + migrations
  server.py    FastAPI JSON API + static GUI
  cli.py       scriptable interface (download, add, list, logs, subs, install-desktop)
  web/         the GUI (vanilla JS, no build step)
tests/         118 offline tests, yt-dlp boundary mocked
```

- **Persist before running**: a job row exists with `status=queued` before a worker sees it.
- **`finished` ≠ done**: a progress hook reporting finished only means the stream ended. Jobs
  move `running → processing → done` and are only `done` after postprocessors finish and the
  final path resolves on disk.
- **Nothing parses stdout**: everything is `YoutubeDL(...).extract_info()`, progress hooks and
  postprocessor hooks.

## Tests

```bash
./.venv/bin/python -m unittest discover -s tests -v     # 118 tests, no network
```

Unit tests never touch the network — the yt-dlp boundary is mocked (including the playlist cap,
the library-key migration, orphan recovery, input validation and the security helpers).

## Where things live

| | |
|---|---|
| Downloads | `~/Videos/YouTube/<channel>/<title> [videoid].<ext>` (configurable) |
| Database | `~/.local/share/youtube-downloader/app.db` (WAL) |
| Engine | the app's own `.venv` (yt-dlp + curl-cffi — managed by `run.sh` / `engine --update`) |
| Cookies | wherever you exported them — the app only reads the path you give it |

## Scope

For personal archival, offline viewing, and content you have the right to download — your own
uploads, Creative Commons/open-licence material, or anything you're licensed to keep. Respect
each site's terms of service and your local copyright law. No DRM circumvention, no paywall
bypass, no bulk-redistribution tooling. Cookies are live credentials: never commit them.

## License

[PolyForm Noncommercial 1.0.0](LICENSE) — free to read, learn from, and use for **noncommercial** purposes. **Commercial use is not permitted** without a separate license from the author.
