# Changelog

## 1.2.0

Everything here came out of running the app against a real 320-item library on a real machine.

### Performance

- **The UI polled `/api/state` every second and it carried the whole library and every job —
  321 KB per second.** The queue and library are now separate, paged endpoints
  (`/api/jobs?status=…`, `/api/library?q=&kind=&sort=&limit=&offset=`) and the poll only carries
  the *active* queue. Measured on the same data: **321 KB → 1.8 KB**.
- Thumbnails now finish loading instead of being re-created every second.
- Rendering is signature-guarded, so a poll that changes nothing does not rebuild the DOM.

### Fixed

- **Preview was unclosable** — `closePreview()` tore the media down but never called
  `dialog.close()`, and that same function was bound to the Close button. Close, Escape and
  backdrop-click now all dismiss it; teardown runs once, from the dialog's `close` event.
- **Play did nothing** — it delegated to `xdg-open`, which exits 0 even when no handler exists,
  so the API reported success while no window appeared. It now launches mpv directly and names
  the player it used; `xdg-open`/`gio open` are fallbacks.
- **MKV preview was a black box at 0:00** — browsers cannot demux Matroska. The dialog now says
  so and points at the system player.
- Launched players became **zombies** under the service and could block on a full stdout pipe:
  output goes to temp files and long-lived children are reaped.
- The download archive silently marked 118 catalogue videos as "done" with no file behind them
  (yt-dlp records ids for entries it only enumerated). Dedupe now lives in `jobs` + `items`;
  the archive is no longer used.
- `/static` is served `no-cache`, so a stale bundle can't hide a fix.

### Added

- **Browser extension** (`extension/`): Download/Subscribe on the watch page, a `⤓` badge on
  every thumbnail in search/channel/home (click = video, shift-click = MP3), a Subscribe/Fetch
  pill on channel pages, and a right-click menu on any video link. Built with DOM calls —
  YouTube's Trusted Types policy makes `innerHTML` throw there.
- **Cookies from an explicit browser profile** (`cookie_profile`), which is what makes Chrome
  Beta/Dev/Canary work — yt-dlp only looks at stable Chrome by default.
- **`adopt`** — registers media files found on disk that the library doesn't know about, repairs
  rows whose path vanished, closes jobs whose output already exists, and deletes `.temp.*` merge
  leftovers. Recovered 247 videos / 46 GB on the machine it was written for.
- **`prune`** — deletes abandoned `.part` fragments by age (44 GB found on the same machine),
  with `--logs N` to trim the event log; runs automatically at startup.
- **Library**: server-side search (title/channel/video id), type filter, five sort orders,
  paging with *Load more*, and a per-item **MP3** button.
- **Queue**: finished jobs are paged separately (`Load older`), so history no longer costs
  anything until you look at it.
- `create_sub` is idempotent — subscribing to the same channel twice returns the existing row
  (URL normalisation ignores case, query strings and trailing slashes).
- Structured audio downloads: MP3 / M4A / FLAC / WAV / Opus from the extension, CLI and API.

### Housekeeping

- 116 offline tests (was 74), including Trusted Types, extension manifest validity, library
  paging/filtering/sorting, subscription dedupe, event pruning and the state payload shape.
- The systemd user service, the autostart env helper and the launcher's self-repair are
  documented in the README.

## 1.1.0

- First release: queue, library, subscriptions, retries with backoff, failure taxonomy
  (auth / geo / unavailable / engine / environment), client ladder, systemd service,
  LAN access with token auth, playback by HTTP Range streaming, desktop menu entry and the
  MIT licence.
